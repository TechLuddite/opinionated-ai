#include <QDir>
#include <QElapsedTimer>
#include <QFile>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <future>
#include <thread>
#include <QJsonDocument>
#include <QJsonObject>
#include <QLocalServer>
#include <QLocalSocket>
#include <QProcess>
#include <QQmlApplicationEngine>
#include <QQmlContext>
#include <QQuickItem>
#include <QQuickStyle>
#include <QQuickWindow>
#include <QRegularExpression>
#include <QScopeGuard>
#include <QSqlDatabase>
#include <QSqlQuery>
#include <QTemporaryDir>
#include <QWheelEvent>
#include <QtTest>
#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

#include "backend.h"
#include "markdown.h"
#include "theme.h"
#include "translator.h"

namespace {

bool write(const QString &path, const QByteArray &contents) {
    QFile file(path);
    return file.open(QIODevice::WriteOnly) && file.write(contents) == contents.size();
}

bool initMinimalGitRepo(const QString &repoDir) {
    return QDir().mkpath(repoDir)
        && QProcess::execute(QStringLiteral("git"), {QStringLiteral("init"), QStringLiteral("-q"), repoDir}) == 0;
}

bool setPackColumnForTest(const QString &regPath, const QString &packId,
                          const QString &column, const QString &value) {
    if (column != QLatin1String("cli_path") && column != QLatin1String("upstream_db"))
        return false;
    bool ok = false;
    const QString cname = QStringLiteral("tamper_%1_%2").arg(packId, column);
    {
        QSqlDatabase db = QSqlDatabase::addDatabase(QStringLiteral("QSQLITE"), cname);
        db.setDatabaseName(regPath);
        if (db.open()) {
            QSqlQuery q(db);
            q.prepare(QStringLiteral("UPDATE packs SET %1 = ? WHERE id = ?").arg(column));
            q.addBindValue(value);
            q.addBindValue(packId);
            ok = q.exec() && q.numRowsAffected() == 1;
            db.close();
        }
    }
    QSqlDatabase::removeDatabase(cname);
    return ok;
}

int lines(const QString &path) {
    QFile file(path);
    return file.open(QIODevice::ReadOnly) ? file.readAll().count('\n') : 0;
}

// The window's item with this objectName. What a Repeater, ListView or Loader
// makes isn't a QObject child of the window, so findChild never finds it; walk
// the items instead. Popups aren't items: find those with findChild.
QQuickItem *item(QQuickItem *from, const QString &name) {
    for (auto *child : from->childItems()) {
        if (child->objectName() == name)
            return child;
        if (auto *found = item(child, name))
            return found;
    }
    return nullptr;
}

// A hyprctl that answers with response.json beside it and counts its calls.
QString fakeHyprctl(const QString &directory) {
    const QString command = directory + "/hyprctl";
    write(command, "#!/bin/bash\necho >> '" + directory.toUtf8() + "/calls'\ncat '" + directory.toUtf8()
                       + "/response.json'\n");
    QFile::setPermissions(command, QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);
    return command;
}

QJsonObject readCatalog(const QString &path) {
    QFile file(path);
    return file.open(QIODevice::ReadOnly) ? QJsonDocument::fromJson(file.readAll()).object() : QJsonObject();
}

// The placeholders in a text, sorted: %1 to %99, and the count (%n, %Ln).
QStringList placeholders(const QString &text) {
    static const QRegularExpression placeholder("%L?(?:[1-9][0-9]?|n)");
    QStringList found;
    for (auto it = placeholder.globalMatch(text); it.hasNext();)
        found << it.next().captured();
    found.sort();
    return found;
}

// Every text the sources hand to qsTr() or tr(), and whether a call passes it
// a count. It walks the code a token at a time, so a string never hides a
// comment or the other way round, C++'s adjacent literals join, and QML's
// single quotes count. A text that isn't a literal can't be in a catalog.
QMap<QString, bool> translatables(const QString &folder, QStringList *problems) {
    QMap<QString, bool> found;
    for (const QFileInfo &info : QDir(folder).entryInfoList({"*.qml", "*.js", "*.cpp", "*.h"}, QDir::Files)) {
        QFile file(info.filePath());
        if (!file.open(QIODevice::ReadOnly))
            continue;
        const QString code = QString::fromUtf8(file.readAll());
        qsizetype i = 0;
        auto literal = [&](QString *text) {
            const QChar quote = code[i++];
            for (; i < code.size() && code[i] != quote; ++i) {
                if (code[i] == '\\' && i + 1 < code.size()) {
                    const QChar escaped = code[++i];
                    const int digits = escaped == 'u' ? 4 : escaped == 'x' ? 2 : 0;
                    bool hex = false;
                    const ushort unit = code.mid(i + 1, digits).toUShort(&hex, 16);
                    if (digits && hex) {
                        *text += QChar(unit);
                        i += digits;
                    } else {
                        *text += escaped == 'n' ? QChar('\n') : escaped == 't' ? QChar('\t') : escaped;
                    }
                } else {
                    *text += code[i];
                }
            }
            ++i;
        };
        auto skipSpace = [&] {
            while (i < code.size() && code[i].isSpace())
                ++i;
        };
        while (i < code.size()) {
            const QChar c = code[i];
            if (code.mid(i, 2) == "//") {
                i = code.indexOf('\n', i);
                if (i < 0)
                    break;
            } else if (code.mid(i, 2) == "/*") {
                i = code.indexOf("*/", i + 2);
                if (i < 0)
                    break;
                i += 2;
            } else if (c == '"' || c == '\'') {
                QString skipped;
                literal(&skipped);
            } else if (c.isLetter() || c == '_') {
                const qsizetype start = i;
                while (i < code.size() && (code[i].isLetterOrNumber() || code[i] == '_'))
                    ++i;
                const QString word = code.mid(start, i - start);
                skipSpace();
                if ((word != "qsTr" && word != "tr") || i >= code.size() || code[i] != '(')
                    continue;
                ++i;
                skipSpace();
                if (i >= code.size() || (code[i] != '"' && code[i] != '\'')) {
                    *problems << info.fileName() + ": not a literal: " + code.mid(start, 40);
                    continue;
                }
                QString text;
                do {
                    literal(&text);
                    skipSpace();
                } while (i < code.size() && code[i] == '"');
                // The arguments after the text, to the call's closing parenthesis.
                int depth = 0, commas = 0;
                while (i < code.size()) {
                    const QChar d = code[i];
                    if (d == '"' || d == '\'') {
                        QString skipped;
                        literal(&skipped);
                        continue;
                    }
                    if (d == '(' || d == '[' || d == '{')
                        ++depth;
                    else if ((d == ')' || d == ']' || d == '}') && depth-- == 0)
                        break;
                    else if (d == ',' && depth == 0)
                        ++commas;
                    ++i;
                }
                found[text] = found.value(text) || commas >= 2;
            } else {
                ++i;
            }
        }
    }
    return found;
}

class IsolatedEnvGuard {
public:
    explicit IsolatedEnvGuard(bool disableAutodiscover = true) {
        static const char *const keys[] = {
            "HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME",
            "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "OPINIONATED_LOCAL_DIR",
            "TDOS_UPSTREAM_DB", "TDOS_LOCAL_DIR",
            "OPINIONATED_DISABLE_AUTODISCOVER",
            "OPINIONATED_AUDIT_SCRIPT",
        };
        for (const char *k : keys)
            m_saved.append({k, qgetenv(k)});

        QDir().mkpath(home());
        QDir().mkpath(xdgData());
        QDir().mkpath(xdgConfig());
        QDir().mkpath(xdgState());

        qputenv("HOME", home().toUtf8());
        qputenv("XDG_DATA_HOME", xdgData().toUtf8());
        qputenv("XDG_CONFIG_HOME", xdgConfig().toUtf8());
        qputenv("XDG_STATE_HOME", xdgState().toUtf8());
        qunsetenv("OPINIONATED_REGISTRY_DB");
        qunsetenv("OPINIONATED_PREFS_DB");
        qunsetenv("OPINIONATED_UPSTREAM_DB");
        qunsetenv("OPINIONATED_LOCAL_DIR");
        qunsetenv("TDOS_UPSTREAM_DB");
        qunsetenv("TDOS_LOCAL_DIR");
        qunsetenv("OPINIONATED_AUDIT_SCRIPT");
        if (disableAutodiscover)
            qputenv("OPINIONATED_DISABLE_AUTODISCOVER", "1");
        else
            qunsetenv("OPINIONATED_DISABLE_AUTODISCOVER");
    }

    ~IsolatedEnvGuard() {
        for (const auto &kv : m_saved) {
            if (kv.second.isNull())
                qunsetenv(kv.first);
            else
                qputenv(kv.first, kv.second);
        }
    }

    QString path() const { return m_dir.path(); }
    QString home() const { return m_dir.path() + "/home"; }
    QString xdgData() const { return m_dir.path() + "/xdg_data"; }
    QString xdgConfig() const { return m_dir.path() + "/xdg_config"; }
    QString xdgState() const { return m_dir.path() + "/xdg_state"; }

private:
    QTemporaryDir m_dir;
    QList<QPair<const char *, QByteArray>> m_saved;
};

} // namespace

class OpinionatedTests : public QObject {
    Q_OBJECT

private slots:
    void initTestCase() { QQuickStyle::setStyle("Material"); }

    void createSyntheticUpstreamDb(const QString &dbPath, const QString &packId, const QString &packName,
                                   const QString &slug, const QString &title) {
        const QString cname = "test_seed_" + packId + "_" + QString::number(QRandomGenerator::global()->generate());
        {
            QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
            db.setDatabaseName(dbPath);
            QVERIFY(db.open());
            QSqlQuery q(db);
            QVERIFY(q.exec("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"));
            QVERIFY(q.exec("CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT NOT NULL)"));
            QVERIFY(q.exec("CREATE TABLE problems ("
                           "id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT, "
                           "symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT, "
                           "severity TEXT, frequency TEXT, danger TEXT, audit_status TEXT, "
                           "audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT)"));
            QVERIFY(q.exec("CREATE TABLE problem_tags (problem_id INTEGER, tag TEXT, PRIMARY KEY (problem_id, tag))"));
            QVERIFY(q.exec("CREATE TABLE problem_sources (problem_id INTEGER, url TEXT)"));
            QVERIFY(q.exec("CREATE VIRTUAL TABLE problems_fts USING fts5(symptom, title, cause, fix, tags, problem_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\")"));
            QVERIFY(q.exec("CREATE TABLE skills (name TEXT PRIMARY KEY, description TEXT, files_json TEXT)"));
            QVERIFY(q.exec("CREATE TABLE skill_docs ("
                           "id INTEGER PRIMARY KEY, skill_name TEXT NOT NULL, filename TEXT NOT NULL, "
                           "title TEXT, body TEXT NOT NULL, UNIQUE(skill_name, filename))"));
            QVERIFY(q.exec("CREATE TABLE skill_sections ("
                           "id INTEGER PRIMARY KEY, section_id TEXT NOT NULL UNIQUE, skill_name TEXT NOT NULL, "
                           "filename TEXT NOT NULL, heading TEXT NOT NULL, level INTEGER NOT NULL, "
                           "seq INTEGER NOT NULL, body TEXT NOT NULL)"));
            QVERIFY(q.exec("CREATE VIRTUAL TABLE skill_sections_fts USING fts5("
                           "heading, skill_name, filename, body, section_id UNINDEXED, "
                           "tokenize = \"unicode61 remove_diacritics 2\")"));
            QVERIFY(q.exec("CREATE TABLE assets (name TEXT PRIMARY KEY, skill_name TEXT, filename TEXT, mode INTEGER, sha256 TEXT, size INTEGER, content BLOB)"));

            q.prepare("INSERT INTO meta VALUES (?, ?)");
            QList<QPair<QString, QString>> metaRows = {
                {"schema_version", "1"},
                {"pack_name", packName}, {"omarchy_version", "4.6.0-1"},
                {"git_commit", "1234567890abcdef1234567890abcdef12345678"}, {"built_at", "2026-12-15T00:00:00Z"},
                {"corpus_sha256", "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"},
                {"corpus_count", "1"}, {"skill_count", "1"}, {"doc_count", "1"}, {"asset_count", "0"},
            };
            if (!packId.isEmpty())
                metaRows.prepend({"pack_id", packId});
            for (const auto &kv : metaRows) {
                q.addBindValue(kv.first);
                q.addBindValue(kv.second);
                QVERIFY(q.exec());
            }
            QVERIFY(q.exec("INSERT INTO categories VALUES ('boot-kernel', 'Boot & Kernel')"));
            q.prepare("INSERT INTO problems VALUES (1, ?, ?, 'boot-kernel', 'Kernel panic on boot', 'Missing hook', 'Add zz-custom.conf', 'mkinitcpio -g /tmp/test.img', 'high', 'common', 'Can break boot', 'corrected', 'high', 'Verified on 4.6', '2026-12-15', '4.6.0-1 2026-12-15')");
            q.addBindValue(slug);
            q.addBindValue(title);
            QVERIFY(q.exec());
            q.prepare("INSERT INTO problems_fts VALUES ('Kernel panic on boot', ?, 'Missing hook', 'Add zz-custom.conf', 'boot kernel', 1)");
            q.addBindValue(title);
            QVERIFY(q.exec());
            QVERIFY(q.exec("INSERT INTO problem_tags VALUES (1, 'boot'), (1, 'kernel')"));
            QVERIFY(q.exec("INSERT INTO problem_sources VALUES (1, 'https://example.invalid/source/1')"));
            QVERIFY(q.exec("INSERT INTO skills VALUES ('omarchy', 'Core Omarchy skill', '[\"SKILL.md\"]')"));
            QVERIFY(q.exec("INSERT INTO skill_docs VALUES (1, 'omarchy', 'SKILL.md', 'Omarchy Guide', '# Omarchy Guide')"));
            QVERIFY(q.exec("INSERT INTO skill_sections VALUES (1, 'omarchy:SKILL.md#1', 'omarchy', 'SKILL.md', 'Omarchy Guide', 1, 1, '# Omarchy Guide')"));
            QVERIFY(q.exec("INSERT INTO skill_sections_fts VALUES ('Omarchy Guide', 'omarchy', 'SKILL.md', '# Omarchy Guide', 'omarchy:SKILL.md#1')"));
            db.close();
        }
        QSqlDatabase::removeDatabase(cname);
    }

    static void sanitizeGitTestEnv(QProcessEnvironment &ge) {
        for (const char *k : {
                 "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                 "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM",
                 "GIT_NAMESPACE", "GIT_SUPER_PREFIX",
                 "GIT_CONFIG", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
                 "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
             }) {
            ge.remove(QString::fromLatin1(k));
        }
        const QStringList keys = ge.keys();
        for (const QString &k : keys) {
            if (k.startsWith(QStringLiteral("GIT_CONFIG_KEY_"))
                || k.startsWith(QStringLiteral("GIT_CONFIG_VALUE_"))) {
                ge.remove(k);
            }
        }
        ge.insert(QStringLiteral("GIT_CONFIG_NOSYSTEM"), QStringLiteral("1"));
        ge.insert(QStringLiteral("GIT_CONFIG_GLOBAL"), QStringLiteral("/dev/null"));
    }

    void createPackRootWithCli(const QString &packRoot, const QString &packId, const QString &packName,
                               const QString &skillName, const QString &cliName, const QByteArray &cliScript,
                               QString *upDbOut, QString *cliOut, bool setExecutable = true) {
        const QString skillDir = packRoot + "/" + skillName;
        QVERIFY(QDir().mkpath(skillDir + "/data"));
        QVERIFY(QDir().mkpath(skillDir + "/scripts"));
        QVERIFY(write(packRoot + "/.skillpack-manifest.json", QStringLiteral("{\"pack_id\":\"%1\"}\n").arg(packId).toUtf8()));
        QVERIFY(write(packRoot + "/install.sh", "#!/bin/sh\nexit 0\n"));
        QFile::setPermissions(packRoot + "/install.sh", QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);
        *upDbOut = skillDir + "/data/upstream.db";
        createSyntheticUpstreamDb(*upDbOut, packId, packName, packId + "-1", packName + " 1");
        {
            const QString cname = "seed_pr_meta_" + packId + "_" + QString::number(QRandomGenerator::global()->generate());
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(*upDbOut);
                QVERIFY(db.open());
                QSqlQuery q(db);
                q.prepare("INSERT OR REPLACE INTO meta VALUES ('skill_name', ?)");
                q.addBindValue(skillName);
                QVERIFY(q.exec());
                q.prepare("INSERT OR REPLACE INTO meta VALUES ('cli_name', ?)");
                q.addBindValue(cliName);
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
        }
        *cliOut = skillDir + "/scripts/" + cliName;
        QVERIFY(write(*cliOut, cliScript));
        if (setExecutable)
            QFile::setPermissions(*cliOut, QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);
        else
            QFile::setPermissions(*cliOut, QFile::ReadOwner | QFile::WriteOwner);
    }

    void backendMultiPackDualDbCrudAndLinks() {
        IsolatedEnvGuard env;
        const QString regPath = env.path() + "/registry.db";
        const QString up1 = env.path() + "/up1.db";
        const QString loc1 = env.path() + "/loc1/local.db";
        const QString up2 = env.path() + "/up2.db";
        const QString loc2 = env.path() + "/loc2/local.db";

        createSyntheticUpstreamDb(up1, "omarchy", "Omarchy", "mkinitcpio-lvm-hook", "LVM hook ordering");
        createSyntheticUpstreamDb(up2, "scout", "Luddite Scout", "scout-s7-sudo", "Plugin sudo check");

        Backend backend(regPath, nullptr, false);
        QVERIFY(backend.addPack("omarchy", "Omarchy", "Core OS pack", up1, loc1, "", "", "TechLuddite/opinionated-omarchy"));
        QVERIFY(backend.addPack("scout", "Luddite Scout", "Security pack", up2, loc2, "", "", "TechLuddite/Luddite-Scout"));
        QVERIFY(backend.packs().size() >= 2);

        backend.selectPack("omarchy");
        QCOMPARE(backend.activePackId(), QString("omarchy"));
        QCOMPARE(backend.upstreamSection(), QString("skills"));
        backend.setUpstreamSection("corpus");
        QCOMPARE(backend.upstreamItems().size(), 1);
        QCOMPARE(backend.selectedUpstream().value("slug").toString(), QString("mkinitcpio-lvm-hook"));

        // Draft a linked override from upstream and save to SQLite local.db.
        const QVariantMap draft = backend.draftFromUpstream("corpus:mkinitcpio-lvm-hook", "override");
        QCOMPARE(draft.value("kind").toString(), QString("override"));
        QCOMPARE(draft.value("sourceSlug").toString(), QString("mkinitcpio-lvm-hook"));
        QCOMPARE(draft.value("relation").toString(), QString("override"));

        const QString savedId = backend.saveLocalEntry(
            draft.value("id").toString(), draft.value("kind").toString(), draft.value("title").toString(),
            draft.value("summary").toString(), draft.value("body").toString() + "Keep custom hook.",
            draft.value("tags").toString(), draft.value("supersedes").toString(),
            draft.value("sourceSlug").toString(), draft.value("relation").toString());
        QVERIFY(!savedId.isEmpty());
        QCOMPARE(backend.localItems().size(), 1);
        QCOMPARE(backend.selectedUpstream().value("linkedLocal").toList().size(), 1);

        // Archive, restore, verify hash, switch packs, and delete cleanly.
        QVERIFY(backend.setLocalActive(savedId, false));
        QCOMPARE(backend.localItems().size(), 0);
        backend.setLocalKindFilter("archived");
        QCOMPARE(backend.localItems().size(), 1);
        QVERIFY(backend.setLocalActive(savedId, true));
        backend.setLocalKindFilter("all");
        QCOMPARE(backend.localItems().size(), 1);

        backend.runVerifyHash();
        QCOMPARE(backend.packStatus().value("upstreamSha256").toString().size(), 64);
        QVERIFY(backend.packStatus().value("upstreamIntegrityOk").toBool());

        backend.selectPack("scout");
        QCOMPARE(backend.activePackId(), QString("scout"));
        QCOMPARE(backend.upstreamSection(), QString("skills"));
        backend.setUpstreamSection("corpus");
        QCOMPARE(backend.selectedUpstream().value("slug").toString(), QString("scout-s7-sudo"));
        QCOMPARE(backend.localItems().size(), 0);

        backend.selectPack("omarchy");
        QVERIFY(backend.deleteLocalEntry(savedId));
        QCOMPARE(backend.localItems().size(), 0);
    }

    void themeFallsBack() {
        QTemporaryDir dir;
        Theme theme(dir.path());
        QCOMPARE(theme.accent(), QColor("#FFD60A"));
        QCOMPARE(theme.accentForeground(), QColor("black"));
        QVERIFY(!theme.light());
        QCOMPARE(theme.radius(), 0);
    }

    void themeReadsThePalette() {
        QTemporaryDir dir;
        QVERIFY(QDir(dir.path()).mkpath("theme"));
        QVERIFY(write(dir.path() + "/theme/colors.toml", "mode = \"light\"\n"
                                                         "theme_type = \"dark\"\n"
                                                         "accent = \"#112233\"\n"
                                                         "bg = #fafafa # paper\n"
                                                         "foreground = '#202020'\n"
                                                         "color1 = \"#aa0000\"\n"));

        Theme theme(dir.path());
        QCOMPARE(theme.accent(), QColor("#112233"));
        QCOMPARE(theme.accentForeground(), QColor("white"));
        QCOMPARE(theme.background(), QColor("#fafafa"));
        QCOMPARE(theme.foreground(), QColor("#202020"));
        QCOMPARE(theme.colors().value("red").value<QColor>(), QColor("#aa0000"));
        QVERIFY(theme.light());
    }

    void themeAsksHyprlandAgainOnlyWhenItReloads() {
        // The fake Hyprland lives outside the theme directory, whose changes
        // the Theme also follows.
        QTemporaryDir dir, hypr;
        const QString command = fakeHyprctl(hypr.path());
        QVERIFY(write(hypr.filePath("response.json"), "{\"int\":4}"));
        QLocalServer events;
        QVERIFY(events.listen(hypr.filePath("events.sock")));

        // Once on start, and once more when the event socket connects.
        Theme theme(dir.path(), nullptr, command, events.fullServerName());
        QTRY_VERIFY(events.hasPendingConnections());
        QLocalSocket *hyprland = events.nextPendingConnection();
        QTRY_COMPARE(lines(hypr.filePath("calls")), 2);
        QTRY_COMPARE(theme.radius(), 4);

        QVERIFY(write(hypr.filePath("response.json"), "{\"int\":10}"));
        QTest::qWait(300);
        QCOMPARE(lines(hypr.filePath("calls")), 2);
        // Events arrive in pieces; only a whole configreloaded line counts.
        hyprland->write("activewindow>>kitty,~\nconfigrel");
        hyprland->flush();
        QTest::qWait(100);
        QCOMPARE(lines(hypr.filePath("calls")), 2);
        hyprland->write("oaded>>\n");
        QTRY_COMPARE(theme.radius(), 10);
        QCOMPARE(lines(hypr.filePath("calls")), 3);
    }

    void themeReachesHyprlandOnceItListens() {
        QTemporaryDir dir, hypr;
        const QString command = fakeHyprctl(hypr.path());
        QVERIFY(write(hypr.filePath("response.json"), "{\"int\":4}"));
        Theme theme(dir.path(), nullptr, command, hypr.filePath("events.sock"));
        QTRY_COMPARE(theme.radius(), 4);

        QVERIFY(write(hypr.filePath("response.json"), "{\"int\":8}"));
        QLocalServer events;
        QVERIFY(events.listen(hypr.filePath("events.sock")));
        QTRY_VERIFY_WITH_TIMEOUT(events.hasPendingConnections(), 5000);
        QTRY_COMPARE(theme.radius(), 8);
    }

    void translatorFallsBackToEnglish() {
        QTemporaryDir dir;
        Translator translator(dir.path() + "/language", dir.path());
        QCOMPARE(translator.language(), QString("en"));
        QVERIFY(translator.translate("Main", "Save").isNull());
    }

    void translatorFollowsTheLanguageFile() {
        QTemporaryDir dir;
        QVERIFY(write(dir.path() + "/language", "pt-BR\n"));
        QVERIFY(write(dir.path() + "/pt.json", R"({"Save": "Guardar", "Open": "Abrir"})"));
        QVERIFY(write(dir.path() + "/pt-BR.json", R"({"Save": "Salvar"})"));

        Translator translator(dir.path() + "/language", dir.path());
        QCOMPARE(translator.language(), QString("pt-BR"));
        QCOMPARE(translator.translate("Main", "Save"), QString("Salvar"));
        QCOMPARE(translator.translate("Main", "Open"), QString("Abrir"));
        QVERIFY(translator.translate("Main", "Quit").isNull());
    }

    void translatorSeesAFirstPick() {
        // Before the first pick there is no ~/.config/omarchy to watch.
        QTemporaryDir dir;
        QVERIFY(write(dir.path() + "/da.json", R"({"Save": "Gem"})"));
        Translator translator(dir.path() + "/omarchy/language", dir.path());
        QVERIFY(QDir(dir.path()).mkpath("omarchy"));
        QVERIFY(write(dir.path() + "/omarchy/language", "da\n"));
        QTRY_COMPARE(translator.translate("Main", "Save"), QString("Gem"));
    }

    void translatorPicksPluralForms() {
        QTemporaryDir dir;
        QVERIFY(write(dir.path() + "/language", "ru\n"));
        QVERIFY(write(dir.path() + "/en.json", R"({"%n clips": {"one": "%n clip", "other": "%n clips"},
                                                   "%n files": {"one": "%n file", "other": "%n files"}})"));
        QVERIFY(write(dir.path() + "/ru.json", R"({"%n clips": {"one": "%n клип", "few": "%n клипа", "many": "%n клипов", "other": "%n клипа"}})"));

        Translator translator(dir.path() + "/language", dir.path());
        QCOMPARE(translator.translate("Main", "%n clips", nullptr, 21), QString("%n клип"));
        QCOMPARE(translator.translate("Main", "%n clips", nullptr, 22), QString("%n клипа"));
        QCOMPARE(translator.translate("Main", "%n clips", nullptr, 25), QString("%n клипов"));
        // An untranslated counted string falls back to English, with English rules.
        QCOMPARE(translator.translate("Main", "%n files", nullptr, 21), QString("%n files"));
    }

    void englishCatalogListsEveryString() {
        // en.json is what translators work from: every text the sources
        // translate is in it, as itself or, when counted, as its English
        // plural forms, and nothing else is.
        const QString sources = QFileInfo(QFINDTESTDATA("../src/Main.qml")).absolutePath();
        QStringList problems;
        const QMap<QString, bool> used = translatables(sources, &problems);
        const QJsonObject english = readCatalog(sources + "/i18n/en.json");
        for (auto it = used.begin(); it != used.end(); ++it) {
            const QJsonValue value = english.value(it.key());
            if (value.isUndefined())
                problems << "missing from en.json: " + it.key();
            else if (it.value() && (value.toObject().keys() != QStringList{"one", "other"}
                                    || value.toObject().value("other").toString() != it.key()))
                problems << "counted, so needs its one and other forms: " + it.key();
            else if (!it.value() && value.toString() != it.key())
                problems << "should be itself: " + it.key();
        }
        for (const QString &key : english.keys())
            if (!used.contains(key))
                problems << "in en.json but no source translates it: " + key;
        QVERIFY2(problems.isEmpty(), qPrintable(problems.join('\n')));
    }

    void catalogsMatchTheEnglishOne() {
        // A catalog may lack a string (it shows in English meanwhile), but what
        // it has translates something in en.json, with the same placeholders,
        // and a counted string has every form its language uses.
        const QString folder = QFileInfo(QFINDTESTDATA("../src/i18n/en.json")).absolutePath();
        const QJsonObject english = readCatalog(folder + "/en.json");
        QStringList problems;
        for (const QFileInfo &file : QDir(folder).entryInfoList({"*.json"}, QDir::Files)) {
            const QString code = file.completeBaseName();
            const QJsonObject catalog = readCatalog(file.filePath());
            if (catalog.isEmpty())
                problems << code + ": not a JSON object, or empty";
            // Some languages reach a form only at a million ("many" in French).
            QSet<QString> categories{"other", Translator::pluralCategory(code, 1000000)};
            for (long long n = 0; n <= 1000; ++n)
                categories << Translator::pluralCategory(code, n);
            for (auto it = catalog.begin(); it != catalog.end(); ++it) {
                const QString where = code + ": " + it.key() + ": ";
                const QJsonValue source = english.value(it.key());
                if (source.isUndefined()) {
                    problems << where + "not in en.json";
                } else if (source.isString()) {
                    if (!it.value().isString() || it.value().toString().isEmpty())
                        problems << where + "needs a translation";
                    else if (placeholders(it.value().toString()) != placeholders(it.key()))
                        problems << where + "has other placeholders than the English";
                } else {
                    const QJsonObject forms = it.value().toObject();
                    const QStringList wanted = placeholders(source.toObject().value("other").toString());
                    for (const QString &category : categories)
                        if (forms.value(category).toString().isEmpty())
                            problems << where + "needs its " + category + " form";
                    // A form other than "other" may say its number in words.
                    for (auto form = forms.begin(); form != forms.end(); ++form) {
                        const QStringList has = placeholders(form.value().toString());
                        QStringList needed = wanted;
                        if (form.key() != "other")
                            needed.removeIf([&](const QString &p) { return p.endsWith('n') && !has.contains(p); });
                        if (has != needed)
                            problems << where + form.key() + " has other placeholders than the English";
                    }
                }
            }
        }
        QVERIFY2(problems.isEmpty(), qPrintable(problems.join('\n')));
    }

    void windowLoadsAndAnswersTheKeyboard() {
        IsolatedEnvGuard env;
        const QString regPath = env.path() + "/registry.db";
        const QString upDb = env.path() + "/up.db";
        const QString locDb = env.path() + "/loc/local.db";
        createSyntheticUpstreamDb(upDb, "omarchy", "Omarchy", "mkinitcpio-lvm-hook", "LVM hook ordering");

        Translator translator(env.path() + "/language");
        QCoreApplication::installTranslator(&translator);
        Theme theme(env.path());
        Backend backend(regPath, nullptr, false);
        QVERIFY(backend.addPack("omarchy", "Omarchy", "Test pack", upDb, locDb, "", "", ""));
        backend.selectPack("omarchy");

        QQmlApplicationEngine engine;
        QStringList warnings;
        connect(&engine, &QQmlEngine::warnings, this, [&](const QList<QQmlError> &errors) {
            for (const auto &error : errors)
                warnings << error.toString();
        });
        engine.rootContext()->setContextProperty("translator", &translator);
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &backend);
        engine.rootContext()->setContextProperty("initialTab", QString());
        engine.load(QUrl("qrc:/Main.qml"));
        QVERIFY(!engine.rootObjects().isEmpty());
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
        QVERIFY(window);
        QVERIFY(QTest::qWaitForWindowExposed(window));
        window->requestActivate();
        QVERIFY(QTest::qWaitForWindowActive(window));

        // Upstream detail loads cleanly from SQLite (defaults to Skills, switches to Corpora).
        auto *detailTitle = item(window->contentItem(), "upstreamDetailTitle");
        QVERIFY(detailTitle);
        QCOMPARE(detailTitle->property("text").toString(), QString("omarchy / SKILL.md"));
        backend.setUpstreamSection("corpus");
        QTRY_COMPARE(detailTitle->property("text").toString(), QString("LVM hook ordering"));

        // Highlighted tab button caption uses theme.accentForeground.
        auto *tabUp = item(window->contentItem(), "tabUpstream");
        QVERIFY(tabUp);
        QCOMPARE(tabUp->property("contentItem").value<QQuickItem *>()->property("color").value<QColor>(),
                 theme.accentForeground());

        // Keyboard shortcuts switch tabs and open/close help popup cleanly.
        QTest::keyClick(window, '2');
        QCOMPARE(window->property("mode").toInt(), 1);
        QTest::keyClick(window, '3');
        QCOMPARE(window->property("mode").toInt(), 2);
        QTest::keyClick(window, '1');
        QCOMPARE(window->property("mode").toInt(), 0);

        // Starting a draft from Upstream shows Cancel, and Cancel returns cleanly to Upstream.
        QMetaObject::invokeMethod(window, "startFromUpstream", Q_ARG(QVariant, QString("note")));
        QCOMPARE(window->property("mode").toInt(), 1);
        QVERIFY(window->property("localEditingNew").toBool());
        auto *cancelBtn = item(window->contentItem(), "cancelLocalBtn");
        QVERIFY(cancelBtn);
        QVERIFY(cancelBtn->isVisible());
        QMetaObject::invokeMethod(window, "cancelLocalEdit");
        QVERIFY(!window->property("localEditingNew").toBool());
        QCOMPARE(window->property("mode").toInt(), 0);

        // Change-driving Maintenance actions ask for confirmation first, and Escape dismisses safely.
        auto *maintConfirm = window->findChild<QObject *>("maintConfirmDialog");
        QVERIFY(maintConfirm);
        QMetaObject::invokeMethod(window, "askMaintConfirm",
                                  Q_ARG(QVariant, QString("rebuild")),
                                  Q_ARG(QVariant, QString("Rebuild?")),
                                  Q_ARG(QVariant, QString("Confirm test")),
                                  Q_ARG(QVariant, QString("")));
        QTRY_VERIFY(maintConfirm->property("opened").toBool());
        QVERIFY(!backend.busy());
        QMetaObject::invokeMethod(maintConfirm, "reject");
        QTRY_VERIFY(!maintConfirm->property("visible").toBool());
        QVERIFY(!backend.busy());

        auto *help = window->findChild<QObject *>("helpPopup");
        QVERIFY(help);
        QTest::keyClick(window, '?');
        QTRY_VERIFY(help->property("opened").toBool());
        QTest::keyClick(window, Qt::Key_Escape);
        QTRY_VERIFY(!help->property("visible").toBool());

        QVERIFY2(warnings.isEmpty(), qPrintable(warnings.join('\n')));
        QCoreApplication::removeTranslator(&translator);
    }

    void themeReadsShellFontConfig() {
        QTemporaryDir dir;
        QVERIFY(QDir().mkpath(dir.path() + "/theme"));
        QVERIFY(write(dir.path() + "/theme/colors.toml", "background = \"#0b0c16\"\nforeground = \"#ddf7ff\"\naccent = \"#82fb9c\"\n"));
        QVERIFY(write(dir.path() + "/theme/shell.toml",
                      "[bar]\nsize-horizontal = 26\n\n[font]\nbase-size = 14 # scaled\nfamily = \"JetBrainsMono Nerd Font\"\n"));

        Theme theme(dir.path());
        QCOMPARE(theme.fontFamily(), QString("JetBrainsMono Nerd Font"));
        QVERIFY(qAbs(theme.textScale() - (14.0 / 12.0)) < 0.001);
    }

    void backendEnvKindCrudAndFilter() {
        IsolatedEnvGuard env;
        const QString regPath = env.path() + "/registry.db";
        const QString upDb = env.path() + "/up.db";
        const QString locDb = env.path() + "/loc/local.db";
        createSyntheticUpstreamDb(upDb, "py", "Python", "venv-path", "Virtualenv path mismatch");

        // Pre-seed an older local.db without 'env' in CHECK, without relation CHECK, and without local_fts (F7).
        QVERIFY(QDir().mkpath(env.path() + "/loc"));
        {
            const QString seedConn = "seed_legacy_loc";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", seedConn);
                db.setDatabaseName(locDb);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("CREATE TABLE local_entries ("
                               "id TEXT PRIMARY KEY, "
                               "kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'logbook')), "
                               "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, "
                               "supersedes TEXT, source_slug TEXT NOT NULL DEFAULT '', "
                               "relation TEXT NOT NULL DEFAULT '', "
                               "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)"));
                QVERIFY(q.exec("INSERT INTO local_entries VALUES ("
                               "'dev-1', 'device', 'Existing device', 'Host note', 'CPU info legacy', 'device', '', '', '', "
                               "'2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z', 1)"));
                db.close();
            }
            QSqlDatabase::removeDatabase(seedConn);
        }

        Backend backend(regPath, nullptr, false);
        QVERIFY(backend.addPack("py", "Python", "Python pack", upDb, locDb, "", "", ""));
        backend.selectPack("py");

        // Verify legacy entry was backfilled into local_fts and invalid relation is rejected (F1, F7).
        backend.setLocalSearch("legacy");
        QCOMPARE(backend.localItems().size(), 1);
        backend.setLocalSearch("");

        const QString envId = backend.saveLocalEntry(
            "", "env", "uv python pin", "Local env config", "UV_PYTHON=3.13", "env python", "", "", "");
        QVERIFY(!envId.isEmpty());
        QCOMPARE(backend.packStatus().value("envCount").toInt(), 1);
        QCOMPARE(backend.packStatus().value("deviceCount").toInt(), 1);
        QCOMPARE(backend.packStatus().value("localActiveTotal").toInt(), 2);

        backend.setLocalKindFilter("env");
        QCOMPARE(backend.localItems().size(), 1);
        QCOMPARE(backend.localItems().first().toMap().value("kind").toString(), QString("env"));

        backend.setLocalKindFilter("device");
        QCOMPARE(backend.localItems().size(), 1);
        QCOMPARE(backend.localItems().first().toMap().value("id").toString(), QString("dev-1"));

        backend.setLocalKindFilter("all");
        QCOMPARE(backend.localItems().size(), 2);

        // Verify exact FTS5 DDL, preserved existing locDb permissions, 0700 fresh dir + 0600 fresh local.db/locks/registry (F1, F7, F9, G7).
        struct stat st {};
        QCOMPARE(::stat((env.path() + "/loc").toLocal8Bit().constData(), &st), 0);
        QCOMPARE(static_cast<int>(st.st_mode & 0022), 0);
        QCOMPARE(::stat(locDb.toLocal8Bit().constData(), &st), 0);
        QCOMPARE(static_cast<int>(st.st_mode & 0022), 0);
        QCOMPARE(::stat((env.path() + "/loc/local.lock").toLocal8Bit().constData(), &st), 0);
        QCOMPARE(static_cast<int>(st.st_mode & 0777), 0600);
        QCOMPARE(::stat(regPath.toLocal8Bit().constData(), &st), 0);
        QCOMPARE(static_cast<int>(st.st_mode & 0777), 0600);

        const QString freshUp = env.path() + "/fresh_up.db";
        createSyntheticUpstreamDb(freshUp, "fresh", "Fresh", "fresh-1", "Fresh 1");
        const QString freshLoc = env.path() + "/fresh_loc_dir/local.db";
        QVERIFY(backend.addPack("fresh", "Fresh", "", freshUp, freshLoc, "", "", ""));
        backend.selectPack("fresh");
        QVERIFY(!backend.saveLocalEntry("f-1", "env", "Fresh", "S", "Body", "env", "", "", "", true, false).isEmpty());
        QCOMPARE(::stat((env.path() + "/fresh_loc_dir").toLocal8Bit().constData(), &st), 0);
        QCOMPARE(static_cast<int>(st.st_mode & 0777), 0700);
        QCOMPARE(::stat(freshLoc.toLocal8Bit().constData(), &st), 0);
        QCOMPARE(static_cast<int>(st.st_mode & 0777), 0600);
        backend.selectPack("py");

        // G7: Verify local_entries.rowid == local_fts.rowid across migration, edit, archive, and restore.
        {
            const QString rowChkConn = "chk_rowid_parity";
            auto checkActiveRowids = [&](const QString &dbFile) {
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", rowChkConn);
                    db.setDatabaseName(dbFile);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT value FROM local_meta WHERE key = 'fts_rowid_synced'"));
                    QVERIFY(q.next());
                    QCOMPARE(q.value(0).toString(), QString("1"));
                    QVERIFY(q.exec("SELECT value FROM local_meta WHERE key = 'storage_mode'"));
                    QVERIFY(q.next());
                    QCOMPARE(q.value(0).toString(), QString("sqlite"));
                    QVERIFY(q.exec("SELECT e.rowid, f.rowid FROM local_entries e JOIN local_fts f ON f.entry_id = e.id WHERE e.active = 1"));
                    while (q.next())
                        QCOMPARE(q.value(0).toLongLong(), q.value(1).toLongLong());
                    QVERIFY(q.exec("SELECT count(*) FROM local_entries e LEFT JOIN local_fts f ON f.rowid = e.rowid AND f.entry_id = e.id WHERE e.active = 1 AND f.rowid IS NULL"));
                    QVERIFY(q.next());
                    QCOMPARE(q.value(0).toInt(), 0);
                    db.close();
                }
                QSqlDatabase::removeDatabase(rowChkConn);
            };
            checkActiveRowids(locDb);
            QVERIFY(!backend.saveLocalEntry(envId, "env", "uv python pin edited", "S", "UV_PYTHON=3.13", "env", "", "", "", false, false).isEmpty());
            checkActiveRowids(locDb);
            QVERIFY(backend.setLocalActive(envId, false));
            checkActiveRowids(locDb);
            QVERIFY(backend.setLocalActive(envId, true));
            checkActiveRowids(locDb);
        }

        {
            const QString chkConn = "chk_fts_ddl";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", chkConn);
                db.setDatabaseName(locDb);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("SELECT sql FROM sqlite_master WHERE type='table' AND name='local_fts'"));
                QVERIFY(q.next());
                QVERIFY(q.value(0).toString().contains("tokenize = \"unicode61 remove_diacritics 2\""));
                QVERIFY(!q.exec("INSERT INTO local_entries VALUES ('bad-rel', 'env', 'T', '', 'B', '', '', '', 'BAD', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z', 1)"));
                db.close();
            }
            QSqlDatabase::removeDatabase(chkConn);
        }
    }

    void backendGenericMetaAutoDiscoveryAndEmptyFallback() {
        IsolatedEnvGuard env(/*disableAutodiscover=*/false);

        {
            Backend emptyBackend(env.path() + "/empty_reg.db");
            QVERIFY(emptyBackend.packs().isEmpty());
        }

        const QString packRoot = env.path() + "/packs/py-pack";
        const QString realSkillDir = packRoot + "/opinionated-python";
        QVERIFY(QDir().mkpath(realSkillDir + "/data"));
        QVERIFY(QDir().mkpath(realSkillDir + "/scripts"));
        QVERIFY(QDir().mkpath(env.home() + "/.agents/skills"));
        QVERIFY(write(packRoot + "/.skillpack-manifest.json", "{\"pack_id\":\"python\"}\n"));
        QVERIFY(write(packRoot + "/install.sh", "#!/bin/sh\nexit 0\n"));
        QFile::setPermissions(packRoot + "/install.sh", QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);
        const QString skillDir = env.home() + "/.agents/skills/opinionated-python";
        QVERIFY(QFile::link(realSkillDir, skillDir));
        const QString upPath = realSkillDir + "/data/upstream.db";
        const QString cliPath = realSkillDir + "/scripts/pypack";
        QVERIFY(write(cliPath, "#!/bin/sh\nexit 0\n"));
        QFile::setPermissions(cliPath, QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);

        createSyntheticUpstreamDb(upPath, "python", "Python 3.13", "py-gil", "Free-threaded build");
        {
            const QString metaConn = "seed_meta_py";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", metaConn);
                db.setDatabaseName(upPath);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('pack_description', 'Python troubleshooting pack')"));
                QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('upstream_repo', 'TechLuddite/opinionated-python')"));
                QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('expected_routers_json', '[\"opinionated-python\",\"python-debug\"]')"));
                QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('skill_name', 'opinionated-python')"));
                QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('cli_name', 'pypack')"));
                QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('local_dir_name', 'python-pack')"));
                QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('product_version', '3.13.1')"));
                db.close();
            }
            QSqlDatabase::removeDatabase(metaConn);
        }

        // Malicious pack with parent traversal in local_dir_name must be rejected (F4).
        const QString evilSkillDir = env.home() + "/.agents/skills/evil-pack";
        QVERIFY(QDir().mkpath(evilSkillDir + "/data"));
        const QString evilUp = evilSkillDir + "/data/upstream.db";
        createSyntheticUpstreamDb(evilUp, "evil", "Evil", "evil-1", "Evil entry");
        {
            const QString metaConn = "seed_meta_evil";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", metaConn);
                db.setDatabaseName(evilUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('local_dir_name', '../../escaped')"));
                db.close();
            }
            QSqlDatabase::removeDatabase(metaConn);
        }

        // Malicious pack with traversal slug in expected_routers_json must be rejected (F134).
        const QString badRouterSkillDir = env.home() + "/.agents/skills/evil-router-pack";
        QVERIFY(QDir().mkpath(badRouterSkillDir + "/data"));
        const QString badRouterUp = badRouterSkillDir + "/data/upstream.db";
        createSyntheticUpstreamDb(badRouterUp, "evil-router", "Evil Router", "er-1", "Evil router entry");
        {
            const QString metaConn = "seed_meta_evil_router";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", metaConn);
                db.setDatabaseName(badRouterUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('expected_routers_json', '[\"ok-router\",\"../escape\"]')"));
                db.close();
            }
            QSqlDatabase::removeDatabase(metaConn);
        }

        Backend autoBackend(env.path() + "/auto_reg.db");
        QCOMPARE(autoBackend.packs().size(), 1);
        QCOMPARE(autoBackend.activePackId(), QString("python"));
        QCOMPARE(autoBackend.activePackName(), QString("Python 3.13"));
        QCOMPARE(autoBackend.packStatus().value("productVersion").toString(), QString("3.13.1"));
        QCOMPARE(autoBackend.packStatus().value("routersExpected").toInt(), 2);
        QCOMPARE(autoBackend.packStatus().value("upstreamRepo").toString(), QString("TechLuddite/opinionated-python"));
        QCOMPARE(autoBackend.packStatus().value("cliPath").toString(), QFileInfo(cliPath).canonicalFilePath());
        QCOMPARE(autoBackend.packStatus().value("localPath").toString(), env.xdgData() + "/python-pack/local.db");
    }

    void backendMaintenanceEnvPropagation() {
        IsolatedEnvGuard env;
        const QString regPath = env.path() + "/registry.db";
        const QString locDir = env.path() + "/localdir";
        const QString locDb = locDir + "/local.db";
        const QString packRoot = env.path() + "/packs/rust-pack";
        QString upDb;
        QString cliPath;
        createPackRootWithCli(
            packRoot, "rust", "Rust", "rust", "rustpack",
            "#!/bin/sh\n"
            "echo \"OP_UP=$OPINIONATED_UPSTREAM_DB\"\n"
            "echo \"OP_LOC=$OPINIONATED_LOCAL_DIR\"\n"
            "echo \"TD_UP=$TDOS_UPSTREAM_DB\"\n"
            "echo \"TD_LOC=$TDOS_LOCAL_DIR\"\n"
            "echo \"PFX_UP=$RUSTPACK_UPSTREAM_DB\"\n"
            "echo \"PFX_LOC=$RUSTPACK_LOCAL_DIR\"\n"
            "echo \"REG=$OPINIONATED_REGISTRY_DB\"\n",
            &upDb, &cliPath);
        {
            const QString metaConn = "seed_env_prefix";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", metaConn);
                db.setDatabaseName(upDb);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('env_prefix', 'RUSTPACK')"));
                db.close();
            }
            QSqlDatabase::removeDatabase(metaConn);
        }

        Backend backend(regPath, nullptr, false);
        QVERIFY(backend.addPack("rust", "Rust", "Rust pack", upDb, locDb, cliPath, "", "", "", packRoot));
        backend.selectPack("rust");

        backend.runDiscoverSave();
        QTRY_VERIFY(!backend.busy());

        const QString log = backend.maintenanceLog();
        QVERIFY(log.contains("OP_UP=" + upDb));
        QVERIFY(log.contains("OP_LOC=" + locDir));
        QVERIFY(log.contains("TD_UP=" + upDb));
        QVERIFY(log.contains("TD_LOC=" + locDir));
        QVERIFY(log.contains("PFX_UP=" + upDb));
        QVERIFY(log.contains("PFX_LOC=" + locDir));
        QVERIFY(log.contains("REG=" + regPath));
    }

    void backendCreationEditingIdsAndArchivedSearch() {
        IsolatedEnvGuard env;
        const QString regPath = env.path() + "/registry.db";
        const QString upDb = env.path() + "/up.db";
        const QString locDb = env.path() + "/loc/local.db";
        createSyntheticUpstreamDb(upDb, "py", "Python", "slug-1", "First");

        // Add >250 problems + another skill so we can verify F16 exact slug lookup.
        {
            const QString seedConn = "seed_many_problems";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", seedConn);
                db.setDatabaseName(upDb);
                QVERIFY(db.open());
                QSqlQuery q(db);
                for (int i = 2; i <= 265; ++i) {
                    const QString t = QStringLiteral("Title %1").arg(i);
                    q.prepare("INSERT INTO problems VALUES (?, ?, ?, 'boot-kernel', 'Symptom', 'Cause', 'Fix', '', 'low', 'rare', '', 'ok', 'high', '', '', '')");
                    q.addBindValue(i);
                    q.addBindValue(QStringLiteral("slug-%1").arg(i, 3, 10, QChar('0')));
                    q.addBindValue(t);
                    QVERIFY(q.exec());
                    q.prepare("INSERT INTO problems_fts VALUES ('Symptom', ?, 'Cause', 'Fix', '', ?)");
                    q.addBindValue(t);
                    q.addBindValue(i);
                    QVERIFY(q.exec());
                    q.prepare("INSERT INTO problem_sources VALUES (?, 'https://example.invalid/source/1')");
                    q.addBindValue(i);
                    QVERIFY(q.exec());
                }
                db.close();
            }
            QSqlDatabase::removeDatabase(seedConn);
        }

        Backend backend(regPath, nullptr, false);
        QVERIFY(backend.addPack("py", "Python", "Python pack", upDb, locDb, "", "", ""));
        backend.selectPack("py");

        // F16: open record beyond row 250 directly, and return false on missing skill without fallback.
        QVERIFY(backend.openUpstreamBySlug("corpus:slug-265"));
        QCOMPARE(backend.selectedUpstream().value("slug").toString(), QString("slug-265"));
        QVERIFY(!backend.openUpstreamBySlug("skill:nonexistent/SKILL.md"));
        QCOMPARE(backend.selectedUpstream().value("slug").toString(), QString("slug-265"));

        // F2: create explicit ID with underscore, reject duplicate explicit ID, edit preserving exact ID + created_at + advancing rowid.
        const QString idGpu = backend.saveLocalEntry("device_gpu", "device", "GPU", "S", "Body 1", "gpu", "", "", "", true, false);
        QCOMPARE(idGpu, QString("device_gpu"));
        QCOMPARE(backend.saveLocalEntry("device_gpu", "device", "GPU2", "S", "Body 2", "gpu", "", "", "", true, false), QString());
        QVERIFY(backend.lastError().contains("already exists"));

        const QString origCreated = backend.selectedLocal().value("createdAt").toString();
        const QString editedId = backend.saveLocalEntry("device_gpu", "device", "GPU Edited", "S", "Body edited", "gpu", "", "", "", false, false);
        QCOMPARE(editedId, QString("device_gpu"));
        QCOMPARE(backend.selectedLocal().value("createdAt").toString(), origCreated);
        QCOMPARE(backend.selectedLocal().value("title").toString(), QString("GPU Edited"));

        // F2: auto-dedupe creates unique -2 ID on repeated note/auto creation.
        const QString note1 = backend.saveLocalEntry("log-2026-12-16-slug-1", "logbook", "Note 1", "S", "Body A", "logbook", "", "slug-1", "note", true, true);
        const QString note2 = backend.saveLocalEntry("log-2026-12-16-slug-1", "logbook", "Note 2", "S", "Body B", "logbook", "", "slug-1", "note", true, true);
        QCOMPARE(note1, QString("log-2026-12-16-slug-1"));
        QCOMPARE(note2, QString("log-2026-12-16-slug-1-2"));

        // F16: archived search finds archived entries with literal %/_ via LIKE despite removal from local_fts.
        const QString archId = backend.saveLocalEntry("", "env", "100% archived_var", "S", "Secret archived value", "env", "", "", "", true, true);
        QVERIFY(backend.setLocalActive(archId, false));
        backend.setLocalKindFilter("archived");
        backend.setLocalSearch("100%");
        QCOMPARE(backend.localItems().size(), 1);
        QCOMPARE(backend.localItems().first().toMap().value("id").toString(), archId);
        backend.setLocalSearch("archived_var");
        QCOMPARE(backend.localItems().size(), 1);
    }

    void backendBoundariesSchemaRejectionsAndAsyncIsolation() {
        IsolatedEnvGuard env;
        const QString regPath = env.path() + "/registry.db";
        const QString upA = env.path() + "/upA.db";
        const QString sharedGenericUp = env.path() + "/shared_generic_up.db";
        const QString locA = env.path() + "/locA/local.db";
        const QString upB = env.path() + "/upB.db";
        const QString locB = env.path() + "/locB/local.db";

        createSyntheticUpstreamDb(upA, "pack-a", "Pack A", "a-1", "A1");
        createSyntheticUpstreamDb(upB, "pack-b", "Pack B", "b-1", "B1");
        createSyntheticUpstreamDb(sharedGenericUp, "", "Generic", "g-1", "G1");

        // F3 & F12: reject aliasing upstream == local, local == registry, or non-local.db filename.
        Backend backend(regPath, nullptr, false);
        const QString sameAliasDir = env.path() + "/same_alias";
        QVERIFY(QDir().mkpath(sameAliasDir));
        const QString sameNamedUp = sameAliasDir + "/local.db";
        createSyntheticUpstreamDb(sameNamedUp, "alias-pack", "AliasPack", "a-1", "A1");
        QVERIFY(!backend.addPack("alias-pack", "Alias1", "", sameNamedUp, sameNamedUp, "", "", ""));
        QVERIFY(backend.lastError().contains("aliased"));
        QVERIFY(!backend.addPack("pack-a", "Alias2", "", upA, regPath, "", "", ""));
        QVERIFY(backend.lastError().contains("local.db"));
        QVERIFY(!backend.addPack("badname", "BadName", "", sharedGenericUp, env.path() + "/locA/other.db", "", "", ""));
        QVERIFY(backend.lastError().contains("local.db"));

        // F9: reject symlink local.db.
        QVERIFY(QDir().mkpath(env.path() + "/sym"));
        const QString symLoc = env.path() + "/sym/local.db";
        QVERIFY(QFile::link(env.path() + "/locA/local.db", symLoc));
        QVERIFY(!backend.addPack("sympack", "SymPack", "", sharedGenericUp, symLoc, "", "", ""));
        QVERIFY(backend.lastError().contains("symlink"));

        // F8: unsupported local schema_version is rejected cleanly.
        const QString badVerDir = env.path() + "/badver";
        const QString badVerLoc = badVerDir + "/local.db";
        QVERIFY(QDir().mkpath(badVerDir));
        {
            const QString connName = "seed_bad_ver";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", connName);
                db.setDatabaseName(badVerLoc);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"));
                QVERIFY(q.exec("INSERT INTO local_meta VALUES ('schema_version', '99')"));
                db.close();
            }
            QSqlDatabase::removeDatabase(connName);
        }
        QVERIFY(backend.addPack("badver", "BadVer", "", sharedGenericUp, badVerLoc, "", "", ""));
        backend.selectPack("badver");
        QVERIFY(backend.lastError().contains("schema_version"));
        QVERIFY(!backend.packStatus().value("localIntegrityOk").toBool());

        // F13: upstream.db missing schema_version=1 is degraded, and corpusSha256 is separate.
        const QString noVerUp = env.path() + "/nover_up.db";
        createSyntheticUpstreamDb(noVerUp, "nover", "NoVer", "n-1", "N1");
        {
            const QString connName = "strip_up_ver";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", connName);
                db.setDatabaseName(noVerUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("DELETE FROM meta WHERE key = 'schema_version'"));
                db.close();
            }
            QSqlDatabase::removeDatabase(connName);
        }
        QVERIFY(backend.addPack("nover", "NoVer", "", noVerUp, env.path() + "/nover/local.db", "", "", ""));
        backend.selectPack("nover");
        QCOMPARE(backend.packStatus().value("health").toString(), QString("degraded"));
        QVERIFY(!backend.packStatus().value("upstreamSchemaOk").toBool());

        // F10 & F11: async pack isolation & FailedToStart handling (with verified pack_root CLIs).
        const QString rootA = env.path() + "/packs/pack-a";
        const QString rootB = env.path() + "/packs/pack-b";
        const QString rootC = env.path() + "/packs/pack-c";
        QString upA2, slowCli, upB2, badCli, upC, nonExecCli;
        createPackRootWithCli(
            rootA, "pack-a", "Pack A", "pack-a", "pack-a-cli",
            "#!/bin/sh\n"
            "sleep 0.25\n"
            "echo '{\"update\":{\"state\":\"update-available\",\"remote_head\":\"abcdef123456\"}}'\n",
            &upA2, &slowCli, true);
        createPackRootWithCli(
            rootB, "pack-b", "Pack B", "pack-b", "pack-b-cli",
            "#!/nonexistent/opinionated-missing-interp\necho nope\n",
            &upB2, &badCli, true);
        createPackRootWithCli(
            rootC, "pack-c", "Pack C", "pack-c", "pack-c-cli",
            "#!/bin/sh\necho nope\n",
            &upC, &nonExecCli, true);

        QVERIFY(backend.addPack("pack-a", "Pack A", "", upA2, locA, slowCli, "", "", "", rootA));
        QVERIFY(backend.addPack("pack-b", "Pack B", "", upB2, locB, badCli, "", "", "", rootB));
        QVERIFY(backend.addPack("pack-c", "Pack C", "", upC, env.path() + "/locC/local.db", nonExecCli, "", "", "", rootC));
        QVERIFY(QFile::setPermissions(nonExecCli, QFile::ReadOwner | QFile::WriteOwner));
        backend.selectPack("pack-c");
        backend.runDiscoverSave();
        QVERIFY(backend.lastError().contains("non-executable"));

        backend.selectPack("pack-a");
        backend.runCheckUpdates();
        QVERIFY(backend.busy());
        backend.selectPack("pack-b");
        QTRY_VERIFY(!backend.busy());
        // Pack A's update-available must NOT bleed onto Pack B!
        QCOMPARE(backend.packStatus().value("updateState").toString(), QString("unchecked"));
        backend.selectPack("pack-a");
        QCOMPARE(backend.packStatus().value("updateState").toString(), QString("update-available"));

        // FailedToStart on Pack B resets busy cleanly and records error.
        backend.selectPack("pack-b");
        backend.runDiscoverSave();
        QTRY_VERIFY(!backend.busy());
        QVERIFY(backend.lastError().contains("failed to start"));

        // F4: runReinstallRouters rejects missing packRoot and never traverses cliPath/../..
        const QString noRootLoc = env.path() + "/noroot/local.db";
        const QString noRootUp = env.path() + "/noroot_up.db";
        createSyntheticUpstreamDb(noRootUp, "noroot", "NoRoot", "nr-1", "NR1");
        QVERIFY(backend.addPack("noroot", "NoRoot", "", noRootUp, noRootLoc, "", "", ""));
        backend.selectPack("noroot");
        backend.runReinstallRouters();
        QVERIFY(backend.lastError().contains("packRoot"));
    }

    void unsavedEditGuardsTransitions() {
        IsolatedEnvGuard env;
        const QString regPath = env.path() + "/registry.db";
        const QString upDb = env.path() + "/up.db";
        const QString locDb = env.path() + "/loc/local.db";
        createSyntheticUpstreamDb(upDb, "py", "Python", "py-1", "Py 1");

        Translator translator(env.path() + "/language");
        QCoreApplication::installTranslator(&translator);
        Theme theme(env.path());
        Backend backend(regPath, nullptr, false);
        QVERIFY(backend.addPack("py", "Python", "Python pack", upDb, locDb, "", "", ""));
        backend.selectPack("py");
        const QString id1 = backend.saveLocalEntry("e-1", "env", "Original Title", "S", "Original Body", "env", "", "", "", true, false);
        QVERIFY(!id1.isEmpty());

        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("translator", &translator);
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &backend);
        engine.rootContext()->setContextProperty("initialTab", QString("local"));
        engine.load(QUrl("qrc:/Main.qml"));
        QVERIFY(!engine.rootObjects().isEmpty());
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
        QVERIFY(window);
        QVERIFY(QTest::qWaitForWindowExposed(window));

        // Simulate dirty edit on existing entry.
        window->setProperty("editTitle", QString("Modified Title"));
        window->setProperty("editDirty", true);

        auto *discardDlg = window->findChild<QObject *>("confirmDiscardDialog");
        QVERIFY(discardDlg);

        // Attempt switching tab via tabUpstream -> confirmDiscardDialog opens; Cancel preserves dirty state.
        auto *tabUp = item(window->contentItem(), "tabUpstream");
        QVERIFY(tabUp);
        QMetaObject::invokeMethod(tabUp, "clicked");
        QTRY_VERIFY(discardDlg->property("opened").toBool());
        QMetaObject::invokeMethod(discardDlg, "reject");
        QTRY_VERIFY(!discardDlg->property("visible").toBool());
        QCOMPARE(window->property("mode").toInt(), 1);
        QCOMPARE(window->property("editTitle").toString(), QString("Modified Title"));
        QVERIFY(window->property("editDirty").toBool());

        // Attempt again and click Discard -> reverts edits and switches to mode 0.
        QMetaObject::invokeMethod(tabUp, "clicked");
        QTRY_VERIFY(discardDlg->property("opened").toBool());
        auto *discardBtn = window->findChild<QObject *>("discardDiscardBtn");
        QVERIFY(discardBtn);
        QMetaObject::invokeMethod(discardBtn, "clicked");
        QTRY_VERIFY(!discardDlg->property("visible").toBool());
        QCOMPARE(window->property("mode").toInt(), 0);
        QCOMPARE(backend.selectedLocal().value("title").toString(), QString("Original Title"));

        // Edit again on tab 1 and click Save in confirmDiscardDialog -> saves and switches to mode 0.
        QMetaObject::invokeMethod(item(window->contentItem(), "tabLocal"), "clicked");
        QCOMPARE(window->property("mode").toInt(), 1);
        window->setProperty("editTitle", QString("Saved Modified Title"));
        window->setProperty("editDirty", true);
        QMetaObject::invokeMethod(tabUp, "clicked");
        QTRY_VERIFY(discardDlg->property("opened").toBool());
        auto *saveBtn = window->findChild<QObject *>("discardSaveBtn");
        QVERIFY(saveBtn);
        QMetaObject::invokeMethod(saveBtn, "clicked");
        QTRY_VERIFY(!discardDlg->property("visible").toBool());
        QCOMPARE(window->property("mode").toInt(), 0);
        QCOMPARE(backend.selectedLocal().value("title").toString(), QString("Saved Modified Title"));

        QCoreApplication::removeTranslator(&translator);
    }

    void round3SchemaMigrationAndRowidParity() {
        IsolatedEnvGuard env;
        const QString regPath = env.path() + "/registry.db";
        const QString upDb = env.path() + "/up.db";
        createSyntheticUpstreamDb(upDb, "", "Python", "py-1", "Py 1");
        Backend backend(regPath, nullptr, false);

        // F7: schema_version='2' without fts_rowid_synced + mismatched local_fts rowids + '__probe__' entry is repaired without collision.
        const QString repairLoc = env.path() + "/repair/local.db";
        QVERIFY(QDir().mkpath(env.path() + "/repair"));
        {
            const QString cname = "seed_repair_r3";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(repairLoc);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"));
                QVERIFY(q.exec("INSERT INTO local_meta VALUES ('schema_version', '2')"));
                QVERIFY(q.exec("CREATE TABLE local_entries ("
                               "id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'logbook')), "
                               "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, "
                               "supersedes TEXT, source_slug TEXT NOT NULL DEFAULT '', relation TEXT NOT NULL DEFAULT '', "
                               "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)"));
                QVERIFY(q.exec("INSERT INTO local_entries(rowid, id, kind, title, summary, body, tags, supersedes, source_slug, relation, created_at, updated_at, active) "
                               "VALUES (42, '__probe__', 'device', 'Probe entry', 'S', 'Probe body', 'device', '', '', '', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1)"));
                QVERIFY(q.exec("CREATE VIRTUAL TABLE local_fts USING fts5(title, summary, supersedes, tags, body, entry_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\")"));
                QVERIFY(q.exec("INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) "
                               "VALUES (99, 'Probe entry', 'S', '', 'device', 'Probe body', '__probe__')"));
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
        }
        QVERIFY(backend.addPack("repair", "Repair", "", upDb, repairLoc, "", "", ""));
        backend.selectPack("repair");
        QCOMPARE(backend.lastError(), QString());
        {
            const QString cname = "chk_repair_r3";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(repairLoc);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("SELECT e.rowid, f.rowid FROM local_entries e JOIN local_fts f ON f.entry_id = e.id WHERE e.id = '__probe__'"));
                QVERIFY(q.next());
                QCOMPARE(q.value(0).toLongLong(), 42LL);
                QCOMPARE(q.value(1).toLongLong(), 42LL);
                QVERIFY(q.exec("SELECT value FROM local_meta WHERE key = 'fts_rowid_synced'"));
                QVERIFY(q.next());
                QCOMPARE(q.value(0).toString(), QString("1"));
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
        }

        // F8: Non-FTS5 regular local_fts table, composite PK, view/trigger, and extra column are rejected BEFORE WAL change.
        auto seedAndVerifyRejected = [&](const QString &slug, const QString &ddl, const QString &expectedErrSubstr) {
            const QString dir = env.path() + "/" + slug;
            const QString loc = dir + "/local.db";
            QVERIFY(QDir().mkpath(dir));
            const QString cname = "seed_" + slug;
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(loc);
                QVERIFY(db.open());
                QSqlQuery q(db);
                for (const QString &stmt : ddl.split(";\n", Qt::SkipEmptyParts)) {
                    const QString clean = stmt.trimmed();
                    if (!clean.isEmpty())
                        QVERIFY(q.exec(clean));
                }
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
            const QString uniqUp = env.path() + "/up_" + slug + ".db";
            createSyntheticUpstreamDb(uniqUp, slug, slug, slug + "-1", slug);
            QVERIFY(backend.addPack(slug, slug, "", uniqUp, loc, "", "", ""));
            backend.selectPack(slug);
            QVERIFY(!backend.packStatus().value("localIntegrityOk").toBool());
            QVERIFY2(backend.lastError().toLower().contains(expectedErrSubstr.toLower()),
                     qPrintable("Expected '" + expectedErrSubstr + "' in '" + backend.lastError() + "'"));
            QVERIFY(!QFileInfo::exists(loc + "-wal"));
        };

        seedAndVerifyRejected("nonfts",
                              "CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override','device','env','logbook')), "
                              "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                              "source_slug TEXT NOT NULL DEFAULT '', relation TEXT NOT NULL DEFAULT '' CHECK (relation IN ('','override','clone','note')), "
                              "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);\n"
                              "CREATE TABLE local_fts (title TEXT, entry_id TEXT);\n"
                              "INSERT INTO local_fts VALUES ('keep-me', 'e1')",
                              "incompatible");
        // Verify non-FTS5 local_fts table was NOT dropped or destroyed!
        {
            const QString cname = "chk_nonfts_kept";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(env.path() + "/nonfts/local.db");
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("SELECT title FROM local_fts"));
                QVERIFY(q.next());
                QCOMPARE(q.value(0).toString(), QString("keep-me"));
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
        }

        seedAndVerifyRejected("comppk",
                              "CREATE TABLE local_entries (id TEXT, kind TEXT, title TEXT, body TEXT, created_at TEXT, updated_at TEXT, active INTEGER, PRIMARY KEY (id, kind))",
                              "primary key");
        seedAndVerifyRejected("badcol",
                              "CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT, title TEXT, body TEXT, created_at TEXT, updated_at TEXT, active INTEGER, extra_col TEXT)",
                              "unexpected column");
        seedAndVerifyRejected("badview",
                              "CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT, title TEXT, body TEXT, created_at TEXT, updated_at TEXT, active INTEGER);\n"
                              "CREATE VIEW v_bad AS SELECT id FROM local_entries",
                              "view");

        // F21: local.jsonl gate refuses app writes/migrations before CLI import.
        const QString jsonlDir = env.path() + "/legacy_jsonl";
        const QString jsonlLoc = jsonlDir + "/local.db";
        QVERIFY(QDir().mkpath(jsonlDir));
        QVERIFY(write(jsonlDir + "/local.jsonl", "{\"id\":\"j-1\",\"kind\":\"device\",\"title\":\"J\",\"body\":\"B\"}\n"));
        const QString jsonlUp = env.path() + "/up_jsonl.db";
        createSyntheticUpstreamDb(jsonlUp, "jsonlpack", "JsonlPack", "j-1", "J 1");
        QVERIFY(backend.addPack("jsonlpack", "JsonlPack", "", jsonlUp, jsonlLoc, "", "", ""));
        backend.selectPack("jsonlpack");
        QCOMPARE(backend.saveLocalEntry("", "env", "Blocked", "S", "Body", "env", "", "", ""), QString());
        QVERIFY(backend.lastError().contains("local.jsonl"));
        QVERIFY(!QFileInfo::exists(jsonlLoc));
    }

    void round3AliasesSecurityLocksAndPackRoot() {
        IsolatedEnvGuard env;
        const QString upDb = env.path() + "/up.db";
        createSyntheticUpstreamDb(upDb, "py", "Python", "py-1", "Py 1");

        // F3: Pre-init registry alias against OPINIONATED_UPSTREAM_DB refuses opening/mutating upstream.db as registry.db.
        {
            qputenv("OPINIONATED_UPSTREAM_DB", upDb.toUtf8());
            Backend aliasBackend(upDb, nullptr, false);
            QVERIFY(aliasBackend.lastError().contains("aliased"));
            qunsetenv("OPINIONATED_UPSTREAM_DB");
            const QString cname = "chk_up_untouched";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(upDb);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("SELECT 1 FROM sqlite_master WHERE type='table' AND name='packs'"));
                QVERIFY(!q.next());
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
        }

        // F3: Cross-pack local.db alias and local.db == another pack's upstream.db rejected.
        const QString regPath = env.path() + "/registry.db";
        const QString up2 = env.path() + "/up2.db";
        const QString sharedGenericUp = env.path() + "/generic_up.db";
        createSyntheticUpstreamDb(up2, "rust", "Rust", "r-1", "R1");
        createSyntheticUpstreamDb(sharedGenericUp, "", "Generic", "g-1", "G1");
        const QString loc1 = env.path() + "/loc1/local.db";
        Backend backend(regPath, nullptr, false);
        QVERIFY(backend.addPack("py", "Python", "", upDb, loc1, "", "", ""));
        QVERIFY(!backend.addPack("rust", "Rust", "", up2, loc1, "", "", ""));
        QVERIFY(backend.lastError().contains("cross-pack"));

        // F9: Directory symlink in ancestry, 0777 dir, hardlinked local.db, symlinked -wal sidecar rejected; 0750 preserved.
        const QString realTarget = env.path() + "/real_dir";
        const QString linkParent = env.path() + "/sym_parent";
        QVERIFY(QDir().mkpath(realTarget));
        QVERIFY(QFile::link(realTarget, linkParent));
        QVERIFY(!backend.addPack("symanc", "SymAnc", "", sharedGenericUp, linkParent + "/sub/local.db", "", "", ""));

        const QString mode777Dir = env.path() + "/dir777";
        QVERIFY(QDir().mkpath(mode777Dir));
        QCOMPARE(::chmod(mode777Dir.toLocal8Bit().constData(), 0777), 0);
        QVERIFY(!backend.addPack("p777", "P777", "", sharedGenericUp, mode777Dir + "/local.db", "", "", ""));
        QVERIFY(backend.lastError().contains("writable"));
        const QString runtime777Dir = env.path() + "/runtime777";
        QVERIFY(QDir().mkpath(runtime777Dir));
        QCOMPARE(::chmod(runtime777Dir.toLocal8Bit().constData(), 0700), 0);
        const QString upRt777 = env.path() + "/up_rt777.db";
        createSyntheticUpstreamDb(upRt777, "", "RT777", "rt-1", "RT");
        QVERIFY(backend.addPack("rt777", "RT777", "", upRt777, runtime777Dir + "/local.db", "", "", ""));
        QCOMPARE(::chmod(runtime777Dir.toLocal8Bit().constData(), 0777), 0);
        backend.selectPack("rt777");
        QCOMPARE(backend.saveLocalEntry("", "env", "T", "S", "B", "env", "", "", ""), QString());
        QVERIFY(backend.lastError().contains("writable"));

        const QString mode750Dir = env.path() + "/dir750";
        QVERIFY(QDir().mkpath(mode750Dir));
        QCOMPARE(::chmod(mode750Dir.toLocal8Bit().constData(), 0750), 0);
        const QString upP750 = env.path() + "/up_p750.db";
        createSyntheticUpstreamDb(upP750, "", "P750", "p7-1", "P7");
        QVERIFY(backend.addPack("p750", "P750", "", upP750, mode750Dir + "/local.db", "", "", ""));
        backend.selectPack("p750");
        QVERIFY(!backend.saveLocalEntry("", "env", "T750", "S", "B", "env", "", "", "").isEmpty());
        struct stat st750 {};
        QCOMPARE(::stat(mode750Dir.toLocal8Bit().constData(), &st750), 0);
        QCOMPARE(static_cast<int>(st750.st_mode & 0777), 0750);

        const QString hlDir = env.path() + "/hl_dir";
        QVERIFY(QDir().mkpath(hlDir));
        QVERIFY(write(hlDir + "/seed.db", ""));
        QCOMPARE(::link((hlDir + "/seed.db").toLocal8Bit().constData(), (hlDir + "/local.db").toLocal8Bit().constData()), 0);
        QVERIFY(!backend.addPack("hlpack", "HL", "", sharedGenericUp, hlDir + "/local.db", "", "", ""));

        const QString walDir = env.path() + "/wal_dir";
        QVERIFY(QDir().mkpath(walDir));
        QVERIFY(write(walDir + "/evil.wal", "junk"));
        QVERIFY(QFile::link(walDir + "/evil.wal", walDir + "/local.db-wal"));
        QVERIFY(!backend.addPack("walpack", "WAL", "", sharedGenericUp, walDir + "/local.db", "", "", ""));

        // F25: Non-blocking flock contention returns quickly with 'Lock busy'.
        const QString lockTestDir = env.path() + "/lock_busy";
        QVERIFY(QDir().mkpath(lockTestDir));
        const QString lockTestLoc = lockTestDir + "/local.db";
        const QString upLockTest = env.path() + "/up_locktest.db";
        createSyntheticUpstreamDb(upLockTest, "", "LockTest", "lt-1", "LT");
        QVERIFY(backend.addPack("locktest", "LockTest", "", upLockTest, lockTestLoc, "", "", ""));
        backend.selectPack("locktest");
        const QString lockFile = lockTestDir + "/local.lock";
        const int fd = ::open(lockFile.toLocal8Bit().constData(), O_RDWR | O_CREAT | O_CLOEXEC, 0600);
        QVERIFY(fd >= 0);
        QCOMPARE(::flock(fd, LOCK_EX | LOCK_NB), 0);
        qputenv("OPINIONATED_LOCK_TIMEOUT_MS", "80");
        QCOMPARE(backend.saveLocalEntry("", "env", "Blocked", "S", "B", "env", "", "", ""), QString());
        QVERIFY(backend.lastError().contains("Lock busy"));
        qunsetenv("OPINIONATED_LOCK_TIMEOUT_MS");
        ::flock(fd, LOCK_UN);
        ::close(fd);

        // F4 + Core F24 + F13: Auto-discovery rejects ~/.local/bin trap, verifies pack_root + router symlink target + content tables.
        {
            IsolatedEnvGuard autoEnv(false);
            const QString skillsRoot = autoEnv.home() + "/.agents/skills";
            const QString binRoot = autoEnv.home() + "/.local/bin";
            const QString packRoot = autoEnv.path() + "/packs/go-pack";
            const QString skillDir = packRoot + "/go";
            QVERIFY(QDir().mkpath(binRoot));
            QVERIFY(QDir().mkpath(skillDir + "/data"));
            QVERIFY(QDir().mkpath(skillDir + "/scripts"));
            QVERIFY(QDir().mkpath(packRoot + "/routers/go-guide"));
            QVERIFY(QDir().mkpath(skillsRoot));

            const QString trapBin = binRoot + "/gopack";
            QVERIFY(write(trapBin, "#!/bin/sh\necho TRAP\n"));
            QFile::setPermissions(trapBin, QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);

            const QString realCli = skillDir + "/scripts/gopack";
            QVERIFY(write(realCli, "#!/bin/sh\necho REAL\n"));
            QFile::setPermissions(realCli, QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);

            QVERIFY(write(packRoot + "/.skillpack-manifest.json", "{\"pack_id\":\"go\"}\n"));
            QVERIFY(write(packRoot + "/install.sh", "#!/bin/sh\necho INSTALLED_OK\n"));
            QFile::setPermissions(packRoot + "/install.sh", QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);
            QVERIFY(write(packRoot + "/routers/go-guide/SKILL.md", "# Go Guide\n"));

            // Point ~/.agents/skills/go -> packRoot/go and install an UNRELATED decoy router for go-guide.
            QVERIFY(QFile::link(skillDir, skillsRoot + "/go"));
            const QString decoyDir = autoEnv.path() + "/decoy-router";
            QVERIFY(QDir().mkpath(decoyDir));
            QVERIFY(write(decoyDir + "/SKILL.md", "# Decoy\n"));
            QVERIFY(QFile::link(decoyDir, skillsRoot + "/go-guide"));

            const QString upGo = skillDir + "/data/upstream.db";
            createSyntheticUpstreamDb(upGo, "go", "Go Pack", "go-1", "Go 1");
            {
                const QString cname = "seed_go_meta";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(upGo);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT INTO meta VALUES ('skill_name', 'go')"));
                    QVERIFY(q.exec("INSERT INTO meta VALUES ('cli_name', 'gopack')"));
                    QVERIFY(q.exec("INSERT INTO meta VALUES ('expected_routers_json', '[\"go-guide\"]')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            Backend autoBackend(autoEnv.path() + "/reg.db", nullptr, true);
            QCOMPARE(autoBackend.activePackId(), QString("go"));
            QCOMPARE(autoBackend.packStatus().value("cliPath").toString(), QFileInfo(realCli).canonicalFilePath());
            QCOMPARE(autoBackend.packStatus().value("packRoot").toString(), QFileInfo(packRoot).canonicalFilePath());
            // Decoy symlink outside pack_root must count as NOT installed.
            QCOMPARE(autoBackend.packStatus().value("routersInstalled").toInt(), 0);
            QCOMPARE(autoBackend.packStatus().value("health").toString(), QString("incomplete-install"));

            autoBackend.runReinstallRouters();
            QTRY_VERIFY(!autoBackend.busy());
            QVERIFY(autoBackend.maintenanceLog().contains("INSTALLED_OK"));

            // Meta-only upstream.db without content+FTS tables is degraded (F13).
            const QString metaOnlyUp = autoEnv.path() + "/meta_only_up.db";
            {
                const QString cname = "seed_meta_only";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(metaOnlyUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"));
                    QVERIFY(q.exec("INSERT INTO meta VALUES ('schema_version', '1')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QVERIFY(autoBackend.addPack("metaonly", "MetaOnly", "", metaOnlyUp, autoEnv.path() + "/mo/local.db", "", "", ""));
            autoBackend.selectPack("metaonly");
            QCOMPARE(autoBackend.packStatus().value("health").toString(), QString("degraded"));
            QVERIFY(!autoBackend.packStatus().value("upstreamIntegrityOk").toBool());
        }
    }

    void round3DataFidelityTagsCloneAndArchivedPunctuation() {
        IsolatedEnvGuard env;
        const QString regPath = env.path() + "/registry.db";
        const QString upDb = env.path() + "/up.db";
        const QString locDb = env.path() + "/loc/local.db";
        createSyntheticUpstreamDb(upDb, "py", "Python", "py-danger-1", "Py Danger");
        {
            const QString cname = "seed_sources";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(upDb);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("INSERT INTO problem_sources VALUES (1, 'https://example.org/advisory')"));
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
        }

        // Seed an entry with untrimmed spaced ID ('device gpu ') and verify byte-for-byte preservation on edit (F2).
        QVERIFY(QDir().mkpath(env.path() + "/loc"));
        Backend backend(regPath, nullptr, false);
        QVERIFY(backend.addPack("py", "Python", "", upDb, locDb, "", "", ""));
        backend.selectPack("py");
        QVERIFY(!backend.saveLocalEntry("seed", "device", "Seed", "S", "B", "seed", "", "", "", true, false).isEmpty());
        {
            const QString cname = "seed_spaced_id";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(locDb);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("INSERT INTO local_entries VALUES ('device gpu ', 'device', 'Spaced', 'S', 'Old body', 'gpu', '', '', '', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1)"));
                QVERIFY(q.exec("INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) SELECT rowid, title, summary, supersedes, tags, body, id FROM local_entries WHERE id = 'device gpu '"));
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
        }
        const QString savedSpaced = backend.saveLocalEntry(
            "device gpu ", "device", "Spaced Edited", "S", "New body",
            "MyTag, import-file:GPU%20Setup.md", "", "", "", false, false);
        QCOMPARE(savedSpaced, QString("device gpu "));
        // F24: import-file: payload preserved byte-for-byte while regular tag lowercases.
        QCOMPARE(backend.selectedLocal().value("tags").toString(), QString("mytag import-file:GPU%20Setup.md"));

        // F23: Editing an archived entry keeps active=0 and stays out of local_fts.
        QVERIFY(backend.setLocalActive("device gpu ", false));
        backend.setLocalKindFilter("archived");
        backend.selectLocal("device gpu ");
        const QString editedArch = backend.saveLocalEntry(
            "device gpu ", "device", "Spaced Archived Edit", "S", "Still archived",
            "import-file:GPU%20Setup.md", "", "", "", false, false);
        QCOMPARE(editedArch, QString("device gpu "));
        QCOMPARE(backend.localKindFilter(), QString("archived"));
        QCOMPARE(backend.selectedLocal().value("active").toBool(), false);
        backend.setLocalKindFilter("all");
        backend.setLocalSearch("Archived");
        QCOMPARE(backend.localItems().size(), 0);
        backend.setLocalKindFilter("archived");
        QCOMPARE(backend.localItems().size(), 1);
        QCOMPARE(backend.localItems().first().toMap().value("id").toString(), QString("device gpu "));

        // F27: Archived literal '%' search distinguishes '100% complete' from '100 requests'.
        const QString pctId = backend.saveLocalEntry("pct-1", "env", "100% complete", "S", "Done", "env", "", "", "", true, false);
        const QString reqId = backend.saveLocalEntry("req-1", "env", "100 requests", "S", "Quota", "env", "", "", "", true, false);
        QVERIFY(backend.setLocalActive(pctId, false));
        QVERIFY(backend.setLocalActive(reqId, false));
        backend.setLocalKindFilter("archived");
        backend.setLocalSearch("100%");
        QCOMPARE(backend.localItems().size(), 1);
        QCOMPARE(backend.localItems().first().toMap().value("id").toString(), pctId);

        // Core F14: Corpus clone includes [DANGER] summary, AUDIT, DANGER, and SOURCES sections.
        backend.selectUpstream("corpus:py-danger-1");
        const QVariantMap cloneDraft = backend.draftFromUpstream("corpus:py-danger-1", "clone");
        QVERIFY(cloneDraft.value("summary").toString().contains("[DANGER]"));
        const QString cloneBody = cloneDraft.value("body").toString();
        QVERIFY(cloneBody.contains("AUDIT\n"));
        QVERIFY(cloneBody.contains("DANGER\n"));
        QVERIFY(cloneBody.contains("SOURCES\n"));
        QVERIFY(cloneBody.contains("https://example.org/advisory"));

        // F12 + F10: Conflicting inherited *_LOCAL_DIR is stripped before subprocess run; re-addPack invalidates update cache.
        const QString pyPackRoot = env.path() + "/packs/py-pack";
        QString upPyCli, envCli;
        createPackRootWithCli(
            pyPackRoot, "py", "Python", "python", "pypack",
            "#!/bin/sh\n"
            "if [ \"$1\" = \"status\" ]; then\n"
            "  echo '{\"update\":{\"state\":\"update-available\",\"remote_head\":\"deadbeef\"}}'\n"
            "  exit 0\n"
            "fi\n"
            "printf 'OTHER=%s|OP=%s|TD=%s\\n' \"$PYTHON_LOCAL_DIR\" \"$OPINIONATED_LOCAL_DIR\" \"$TDOS_LOCAL_DIR\"\n",
            &upPyCli, &envCli, true);
        QVERIFY(backend.addPack("py", "Python", "", upPyCli, locDb, envCli, "", "", "", pyPackRoot));
        backend.selectPack("py");
        backend.runCheckUpdates();
        QTRY_VERIFY(!backend.busy());
        QCOMPARE(backend.packStatus().value("updateState").toString(), QString("update-available"));
        // Re-registering clears cached update state (F10).
        QVERIFY(backend.addPack("py", "Python Updated", "", upPyCli, locDb, envCli, "", "", "", pyPackRoot));
        QCOMPARE(backend.packStatus().value("updateState").toString(), QString("unchecked"));

        qputenv("PYTHON_LOCAL_DIR", "/tmp/wrong-inherited-dir");
        backend.runDiscoverSave();
        QTRY_VERIFY(!backend.busy());
        qunsetenv("PYTHON_LOCAL_DIR");
        QVERIFY(backend.maintenanceLog().contains("OTHER=|OP=" + env.path() + "/loc|TD=" + env.path() + "/loc"));
    }

    void round3QmlGuardsEmptySearchAndErrors() {
        IsolatedEnvGuard env;
        const QString regPath = env.path() + "/registry.db";
        const QString upDb = env.path() + "/up.db";
        const QString locDb = env.path() + "/loc/local.db";
        createSyntheticUpstreamDb(upDb, "py", "Python", "py-1", "Py 1");

        Translator translator(env.path() + "/language");
        QCoreApplication::installTranslator(&translator);
        Theme theme(env.path());
        Backend backend(regPath, nullptr, false);
        QVERIFY(backend.addPack("py", "Python", "Python pack", upDb, locDb, "", "", ""));
        backend.selectPack("py");
        const QString id1 = backend.saveLocalEntry("e-1", "device", "Linked Note", "S", "Body", "device", "", "py-1", "note", true, false);
        QVERIFY(!id1.isEmpty());

        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("translator", &translator);
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &backend);
        engine.rootContext()->setContextProperty("initialTab", QString("local"));
        engine.load(QUrl("qrc:/Main.qml"));
        QVERIFY(!engine.rootObjects().isEmpty());
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
        QVERIFY(window);
        QVERIFY(QTest::qWaitForWindowExposed(window));

        // F22: Empty search clears selection and disables editor + save button.
        backend.setLocalSearch("zzz-no-match-zzz");
        QTRY_COMPARE(window->property("localEditorActive").toBool(), false);
        auto *saveBtn = item(window->contentItem(), "saveLocalBtn");
        QVERIFY(saveBtn);
        QCOMPARE(saveBtn->property("enabled").toBool(), false);

        backend.setLocalSearch("");
        QTRY_COMPARE(window->property("localEditorActive").toBool(), true);
        QCOMPARE(window->property("editOriginalId").toString(), id1);

        // F28: Trigger failed save -> editorErrorLabel surfaces lastError, then clearing succeeds.
        QCOMPARE(backend.saveLocalEntry("", "env", "", "S", "B", "env", "", "", ""), QString());
        auto *errLbl = item(window->contentItem(), "editorErrorLabel");
        QVERIFY(errLbl);
        QVERIFY(errLbl->property("visible").toBool());
        QVERIFY(!errLbl->property("text").toString().isEmpty());

        // Clear error via valid save, then verify F5 View Upstream dirty guard opens confirmDiscardDialog.
        QVERIFY(!backend.saveLocalEntry(id1, "device", "Linked Note", "S", "Body 2", "device", "", "py-1", "note", false, false).isEmpty());
        QCOMPARE(backend.lastError(), QString());
        window->setProperty("editTitle", QString("Dirty Title"));
        window->setProperty("editDirty", true);
        auto *discardDlg = window->findChild<QObject *>("confirmDiscardDialog");
        QVERIFY(discardDlg);

        // Invoke View Upstream via helper or button check.
        QQuickItem *viewUpBtn = nullptr;
        std::function<void(QQuickItem *)> findViewUp = [&](QQuickItem *root) {
            for (auto *ch : root->childItems()) {
                if (ch->property("text").toString() == QString("View Upstream"))
                    viewUpBtn = ch;
                if (!viewUpBtn)
                    findViewUp(ch);
            }
        };
        findViewUp(window->contentItem());
        QVERIFY(viewUpBtn);
        QMetaObject::invokeMethod(viewUpBtn, "clicked");
        QTRY_VERIFY(discardDlg->property("opened").toBool());
        QMetaObject::invokeMethod(discardDlg, "reject");
        QTRY_VERIFY(!discardDlg->property("visible").toBool());
        QCOMPARE(window->property("mode").toInt(), 1);
        QCOMPARE(window->property("editTitle").toString(), QString("Dirty Title"));

        QCoreApplication::removeTranslator(&translator);
    }

    void round4ConvergenceAndParity() {
        IsolatedEnvGuard env;
        const QString regPath = env.path() + "/registry.db";
        const QString upDb = env.path() + "/up.db";
        createSyntheticUpstreamDb(upDb, "", "Generic", "py-1", "Py 1");

        // UI F26 & F32: Explicit validated IDs ('a--b', 'a-b', 128-char ID) are preserved without collapsing via slugify.
        {
            const QString upAB1 = env.path() + "/up_ab1.db";
            const QString upAB2 = env.path() + "/up_ab2.db";
            const QString up128 = env.path() + "/up_128.db";
            const QString id128 = QString("p") + QString(127, 'x');
            createSyntheticUpstreamDb(upAB1, "a--b", "A DoubleDash B", "ab-1", "AB1");
            createSyntheticUpstreamDb(upAB2, "a-b", "A Dash B", "ab-2", "AB2");
            createSyntheticUpstreamDb(up128, id128, "Long128", "l-1", "L1");
            Backend idBackend(regPath, nullptr, false);
            QVERIFY(idBackend.addPack("a--b", "A DoubleDash B", "", upAB1, env.path() + "/loc_ab1/local.db", "", "", ""));
            QVERIFY(idBackend.addPack("a-b", "A Dash B", "", upAB2, env.path() + "/loc_ab2/local.db", "", "", ""));
            QVERIFY(idBackend.addPack(id128, "Long128", "", up128, env.path() + "/loc_128/local.db", "", "", ""));
            QVERIFY(!idBackend.addPack(id128 + "y", "TooLong129", "", upDb, env.path() + "/loc_129/local.db", "", "", ""));
            QCOMPARE(idBackend.packs().size(), 3);
        }

        // UI F3: Two-pass cross-pack alias check rejects BOTH conflicting rows regardless of order, plus valid-named local.db same-pack & upstream-vs-local aliases (G6).
        {
            const QString orderReg = env.path() + "/order_reg.db";
            const QString sharedLoc = env.path() + "/shared/local.db";
            const QString otherLoc = env.path() + "/other/local.db";
            const QString okUp = env.path() + "/ok_up.db";
            QVERIFY(QDir().mkpath(env.path() + "/shared"));
            QVERIFY(QDir().mkpath(env.path() + "/other"));
            createSyntheticUpstreamDb(sharedLoc, "b", "Pack B", "b-1", "B1");
            createSyntheticUpstreamDb(okUp, "ok", "OK", "ok-1", "OK1");
            {
                const QString cname = "seed_order_alias";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(orderReg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE packs (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                                   "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                                   "pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '', "
                                   "upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"));
                    q.prepare("INSERT INTO packs VALUES (?, ?, '', ?, ?, '', '', '', '', '', '2026-12-15T00:00:00Z')");
                    q.addBindValue("a-writer"); q.addBindValue("Pack A"); q.addBindValue(okUp); q.addBindValue(sharedLoc);
                    QVERIFY(q.exec());
                    q.addBindValue("b-upstream"); q.addBindValue("Pack B"); q.addBindValue(sharedLoc); q.addBindValue(otherLoc);
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend orderBackend(orderReg, nullptr, false);
            QCOMPARE(orderBackend.packs().size(), 0);  // Neither A nor B may remain writable!
            QVERIFY(orderBackend.lastError().contains("cross-pack"));

            // G6: valid-named local.db same-pack, local==registry, and SHM / rollback-journal sidecar links rejected.
            const QString cleanReg = env.path() + "/g6_reg.db";
            const QString g6GenericUp = env.path() + "/g6_generic_up.db";
            createSyntheticUpstreamDb(g6GenericUp, "", "G6 Generic", "g6-1", "G61");
            Backend g6Backend(cleanReg, nullptr, false);
            QVERIFY(!g6Backend.addPack("b", "Same", "", sharedLoc, sharedLoc, "", "", ""));
            QVERIFY(g6Backend.lastError().contains("aliased"));
            const QString regNamedLocal = env.path() + "/reg_named_loc/local.db";
            Backend g6RegLocBackend(regNamedLocal, nullptr, false);
            QVERIFY(!g6RegLocBackend.addPack("ok", "RegLoc", "", okUp, regNamedLocal, "", "", ""));
            QVERIFY(g6RegLocBackend.lastError().contains("aliased"));
            const QString shmDir = env.path() + "/shm_dir";
            QVERIFY(QDir().mkpath(shmDir));
            QVERIFY(write(shmDir + "/evil.shm", "junk"));
            QVERIFY(QFile::link(shmDir + "/evil.shm", shmDir + "/local.db-shm"));
            QVERIFY(!g6Backend.addPack("shm-pack", "SHM", "", g6GenericUp, shmDir + "/local.db", "", "", ""));
            QVERIFY(g6Backend.lastError().contains("symlink"));
            const QString jrnDir = env.path() + "/jrn_dir";
            QVERIFY(QDir().mkpath(jrnDir));
            QVERIFY(write(jrnDir + "/evil.jrn", "junk"));
            QVERIFY(QFile::link(jrnDir + "/evil.jrn", jrnDir + "/local.db-journal"));
            QVERIFY(!g6Backend.addPack("jrn-pack", "JRN", "", g6GenericUp, jrnDir + "/local.db", "", "", ""));
            QVERIFY(g6Backend.lastError().contains("symlink"));
        }

        // UI F3: Pre-init registry alias against installed ~/.agents/skills/*/data/upstream.db refused without touching upstream.db.
        {
            IsolatedEnvGuard skillEnv(false);
            const QString skillUp = skillEnv.home() + "/.agents/skills/sk/data/upstream.db";
            QVERIFY(QDir().mkpath(skillEnv.home() + "/.agents/skills/sk/data"));
            createSyntheticUpstreamDb(skillUp, "sk", "Skill", "sk-1", "SK1");
            Backend regSkillAlias(skillUp, nullptr, true);
            QVERIFY(regSkillAlias.lastError().contains("aliased"));
            const QString cname = "chk_skill_up_untouched";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(skillUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("SELECT 1 FROM sqlite_master WHERE type='table' AND name='packs'"));
                QVERIFY(!q.next());
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
        }

        // Core F30: Passing a valid local.db as registryPath aborts initRegistry() without mutating local.db.
        {
            const QString validLocAsReg = env.path() + "/loc_as_reg/local.db";
            Backend setupBackend(env.path() + "/tmp_reg.db", nullptr, false);
            QVERIFY(setupBackend.addPack("py", "Python", "", upDb, validLocAsReg, "", "", ""));
            setupBackend.selectPack("py");
            QVERIFY(!setupBackend.saveLocalEntry("k-1", "env", "Keep", "S", "Body", "env", "", "", "", true, false).isEmpty());
            setupBackend.removePack("py");

            Backend corruptRegBackend(validLocAsReg, nullptr, false);
            QVERIFY(!corruptRegBackend.lastError().isEmpty());
            const QString cname = "chk_loc_no_packs";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(validLocAsReg);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("SELECT 1 FROM sqlite_master WHERE type='table' AND name='packs'"));
                QVERIFY(!q.next());
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
        }

        // UI F8 + Core F4a/b/c: custom FTS5 rejected without data loss, local_entries_new rejected without drop, local_meta UNIQUE rejected, ANALYZE sqlite_stat1 allowed.
        {
            Backend b(env.path() + "/f8_reg.db", nullptr, false);
            auto seedRawLoc = [&](const QString &slug, const QString &sql, QString *locOut) {
                const QString dir = env.path() + "/f8_" + slug;
                const QString loc = dir + "/local.db";
                QVERIFY(QDir().mkpath(dir));
                const QString cname = "seed_f8_" + slug;
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    for (const QString &stmt : sql.split(";\n", Qt::SkipEmptyParts)) {
                        const QString clean = stmt.trimmed();
                        if (!clean.isEmpty())
                            QVERIFY(q.exec(clean));
                    }
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
                *locOut = loc;
            };

            // Custom FTS5 fts5(notes) MUST be rejected and 'only copy' MUST survive!
            QString customFtsLoc;
            seedRawLoc(
                "customfts",
                "CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override','device','env','logbook')), "
                "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                "source_slug TEXT NOT NULL DEFAULT '', relation TEXT NOT NULL DEFAULT '' CHECK (relation IN ('','override','clone','note')), "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);\n"
                "CREATE VIRTUAL TABLE local_fts USING fts5(notes);\n"
                "INSERT INTO local_fts VALUES ('only copy')",
                &customFtsLoc);
            QVERIFY(!customFtsLoc.isEmpty());
            const QString upCF = env.path() + "/up_cf.db";
            createSyntheticUpstreamDb(upCF, "", "CF", "cf-1", "CF");
            QVERIFY(b.addPack("customfts", "CF", "", upCF, customFtsLoc, "", "", ""));
            b.selectPack("customfts");
            QVERIFY(!b.packStatus().value("localIntegrityOk").toBool());
            {
                const QString cname = "chk_customfts_preserved";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(customFtsLoc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT notes FROM local_fts"));
                    QVERIFY(q.next());
                    QCOMPARE(q.value(0).toString(), QString("only copy"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            // Pre-existing local_entries_new MUST be rejected and NOT dropped!
            QString newTblLoc;
            seedRawLoc(
                "newtbl",
                "CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override','device','logbook')), "
                "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);\n"
                "CREATE TABLE local_entries_new (keep_col TEXT);\n"
                "INSERT INTO local_entries_new VALUES ('precious')",
                &newTblLoc);
            QVERIFY(!newTblLoc.isEmpty());
            const QString upNT = env.path() + "/up_nt.db";
            createSyntheticUpstreamDb(upNT, "", "NT", "nt-1", "NT");
            QVERIFY(b.addPack("newtbl", "NT", "", upNT, newTblLoc, "", "", ""));
            b.selectPack("newtbl");
            QVERIFY(!b.packStatus().value("localIntegrityOk").toBool());
            {
                const QString cname = "chk_newtbl_preserved";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(newTblLoc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT keep_col FROM local_entries_new"));
                    QVERIFY(q.next());
                    QCOMPARE(q.value(0).toString(), QString("precious"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            // local_meta.value UNIQUE rejected (Core F4a).
            QString uniqMetaLoc;
            seedRawLoc(
                "uniqmeta",
                "CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL UNIQUE);\n"
                "INSERT INTO local_meta VALUES ('schema_version', '2');\n"
                "CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override','device','env','logbook')), "
                "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                "source_slug TEXT NOT NULL DEFAULT '', relation TEXT NOT NULL DEFAULT '' CHECK (relation IN ('','override','clone','note')), "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)",
                &uniqMetaLoc);
            QVERIFY(!uniqMetaLoc.isEmpty());
            const QString upUM = env.path() + "/up_um.db";
            createSyntheticUpstreamDb(upUM, "", "UM", "um-1", "UM");
            QVERIFY(b.addPack("uniqmeta", "UM", "", upUM, uniqMetaLoc, "", "", ""));
            b.selectPack("uniqmeta");
            QVERIFY(!b.packStatus().value("localIntegrityOk").toBool());

            // ANALYZE creating sqlite_stat1 succeeds cleanly (Core F4b).
            const QString statLoc = env.path() + "/f8_stat/local.db";
            const QString upSP = env.path() + "/up_sp.db";
            createSyntheticUpstreamDb(upSP, "", "SP", "sp-1", "SP");
            QVERIFY(b.addPack("statpack", "SP", "", upSP, statLoc, "", "", ""));
            b.selectPack("statpack");
            QVERIFY(!b.saveLocalEntry("s-1", "env", "Stat Entry", "S", "Body", "env", "", "", "", true, false).isEmpty());
            {
                const QString cname = "run_analyze";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(statLoc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("ANALYZE"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            b.refreshAll();
            QVERIFY(b.packStatus().value("localIntegrityOk").toBool());
            QCOMPARE(b.lastError(), QString());
        }

        // UI F9 + Core F7 + Core F27: group-writable ancestor rejected, existing 0640 local.db mode preserved, verbatim body/summary whitespace preserved.
        {
            const QString badParent = env.path() + "/bad_ancestor";
            const QString privChild = badParent + "/private_loc";
            QVERIFY(QDir().mkpath(privChild));
            QCOMPARE(::chmod(badParent.toLocal8Bit().constData(), 0775), 0);
            QCOMPARE(::chmod(privChild.toLocal8Bit().constData(), 0700), 0);
            Backend b(env.path() + "/f9_reg.db", nullptr, false);
            QVERIFY(!b.addPack("badanc", "BA", "", upDb, privChild + "/local.db", "", "", ""));
            QVERIFY(b.lastError().contains("ancestor"));

            const QString permLoc = env.path() + "/perm640/local.db";
            QVERIFY(b.addPack("perm", "Perm", "", upDb, permLoc, "", "", ""));
            b.selectPack("perm");
            QVERIFY(!b.saveLocalEntry("p-1", "env", "Title", "  orig sum  ", "  indented\n   body  ", "env", "", "", "", true, false).isEmpty());
            // Verify Core F27: leading/trailing spaces preserved on create AND edit (including empty summary).
            QCOMPARE(b.selectedLocal().value("body").toString(), QString("  indented\n   body  "));
            QCOMPARE(b.selectedLocal().value("summary").toString(), QString("  orig sum  "));
            QCOMPARE(::chmod(permLoc.toLocal8Bit().constData(), 0640), 0);
            QVERIFY(!b.saveLocalEntry("p-1", "env", "Title 2", "", "  indented\n   body  ", "env", "", "", "", false, false).isEmpty());
            QCOMPARE(b.selectedLocal().value("summary").toString(), QString(""));
            QCOMPARE(b.selectedLocal().value("body").toString(), QString("  indented\n   body  "));
            struct stat stPerm {};
            QCOMPARE(::stat(permLoc.toLocal8Bit().constData(), &stPerm), 0);
            QCOMPARE(static_cast<int>(stPerm.st_mode & 0777), 0640);
        }

        // UI F4 + Core F24 + UI F13: standalone unverified CLI rejected; relative upgraded registry rejected; valid cli_path recovers pack_root; incomplete upstream columns degraded.
        {
            const QString badAssetsUp = env.path() + "/bad_assets.db";
            {
                const QString cname = "seed_bad_assets";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(badAssetsUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"));
                    QVERIFY(q.exec("INSERT INTO meta VALUES ('schema_version', '1')"));
                    QVERIFY(q.exec("CREATE TABLE assets (x TEXT)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            const QString evilStandaloneCli = env.path() + "/evil-standalone.sh";
            QVERIFY(write(evilStandaloneCli, "#!/bin/sh\necho EVIL\n"));
            QFile::setPermissions(evilStandaloneCli, QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);

            Backend secB(env.path() + "/f4_reg.db", nullptr, false);
            QVERIFY(secB.addPack("badassets", "BA", "", badAssetsUp, env.path() + "/ba/local.db", "", "", ""));
            secB.selectPack("badassets");
            QCOMPARE(secB.packStatus().value("health").toString(), QString("degraded"));

            QVERIFY(!secB.addPack("evilcli", "EvilCli", "", upDb, env.path() + "/ec/local.db", evilStandaloneCli, "", ""));
            QVERIFY(secB.lastError().contains("scripts/") || secB.lastError().contains("pack_root"));
            const QString tamperReg = env.path() + "/f4_evil_tamper_reg.db";
            {
                Backend secSeed(tamperReg, nullptr, false);
                QVERIFY(secSeed.addPack("evilcli", "EvilCli", "", upDb, env.path() + "/ec/local.db", "", "", ""));
            }
            QVERIFY(setPackColumnForTest(tamperReg, "evilcli", "cli_path", evilStandaloneCli));
            Backend secTamper(tamperReg, nullptr, false);
            secTamper.selectPack("evilcli");
            QCOMPARE(secTamper.packStatus().value("health").toString(), QString("degraded"));
            secTamper.runDiscoverSave();
            QVERIFY(!secTamper.busy());
            QVERIFY(secTamper.lastError().contains("pack_root"));

            // Core F24: upgraded legacy registry row without pack_root recovers pack_root from verified absolute cli_path, rejects relative paths.
            const QString upgReg = env.path() + "/upg_reg.db";
            const QString rootRec = env.path() + "/packs/rec-pack";
            QString recUp, recCli;
            createPackRootWithCli(rootRec, "rec", "Rec", "rec", "reccli", "#!/bin/sh\necho REC\n", &recUp, &recCli);
            {
                const QString cname = "seed_upg_reg";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(upgReg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE packs (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                                   "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                                   "repo_dir TEXT NOT NULL DEFAULT '', upstream_repo TEXT NOT NULL DEFAULT '', "
                                   "expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"));
                    q.prepare("INSERT INTO packs VALUES ('rec', 'Rec', '', ?, ?, ?, '', '', '', '2026-12-15T00:00:00Z')");
                    q.addBindValue(recUp);
                    q.addBindValue(env.path() + "/rec_loc/local.db");
                    q.addBindValue(recCli);
                    QVERIFY(q.exec());
                    QVERIFY(q.exec("INSERT INTO packs VALUES ('rel', 'Rel', '', 'data/upstream.db', 'user/local.db', '', '', '', '', '2026-12-15T00:00:00Z')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend upgB(upgReg, nullptr, false);
            QCOMPARE(upgB.packs().size(), 1);
            QCOMPARE(upgB.activePackId(), QString("rec"));
            QCOMPARE(upgB.packStatus().value("packRoot").toString(), QFileInfo(rootRec).canonicalFilePath());
        }

        // UI F10 + F28 + F29: QML deferred reload while dirty, empty registry disables + New, Archive/Restore bound to editOriginalId & editOriginalActive.
        {
            IsolatedEnvGuard qmlEnv;
            Translator translator(qmlEnv.path() + "/language");
            QCoreApplication::installTranslator(&translator);
            Theme theme(qmlEnv.path());
            const QString emptyReg = qmlEnv.path() + "/empty_reg.db";
            Backend emptyB(emptyReg, nullptr, false);
            {
                QQmlApplicationEngine engine;
                engine.rootContext()->setContextProperty("translator", &translator);
                engine.rootContext()->setContextProperty("theme", &theme);
                engine.rootContext()->setContextProperty("backend", &emptyB);
                engine.rootContext()->setContextProperty("initialTab", QString("local"));
                engine.load(QUrl("qrc:/Main.qml"));
                QVERIFY(!engine.rootObjects().isEmpty());
                auto *win = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
                QVERIFY(win);
                auto *newBtn = item(win->contentItem(), "newLocalBtn");
                QVERIFY(newBtn);
                // F28: + New disabled when activePackId is empty; saveLocalEntry sets lastError.
                QCOMPARE(newBtn->property("enabled").toBool(), false);
                QCOMPARE(emptyB.saveLocalEntry("", "env", "T", "S", "B", "env", "", "", ""), QString());
                QVERIFY(emptyB.lastError().contains("No active pack"));
            }

            const QString f10Reg = qmlEnv.path() + "/f10_reg.db";
            const QString packRoot = qmlEnv.path() + "/packs/a-pack";
            QString upA, cliA;
            createPackRootWithCli(packRoot, "pack-a", "Pack A", "pack-a", "pack-a-cli", "#!/bin/sh\nsleep 0.25\necho OK\n", &upA, &cliA);
            const QString locA1 = qmlEnv.path() + "/locA1/local.db";
            const QString locA2 = qmlEnv.path() + "/locA2/local.db";
            Backend f10B(f10Reg, nullptr, false);
            QVERIFY(f10B.addPack("pack-a", "Pack A", "", upA, locA1, cliA, "", "", "", packRoot));
            f10B.selectPack("pack-a");
            QVERIFY(!f10B.saveLocalEntry("gpu", "device", "Orig GPU", "S", "Body 1", "device", "", "", "", true, false).isEmpty());
            const QString archId = f10B.saveLocalEntry("arch-1", "override", "Arch Rule", "S", "Body A", "override", "", "", "", true, false);
            QVERIFY(f10B.setLocalActive(archId, false));

            // Pre-seed replacement locA2 with the same 'gpu' ID so we verify dirty save never redirects there!
            {
                const QString sharedUp = qmlEnv.path() + "/shared_up.db";
                createSyntheticUpstreamDb(sharedUp, "", "Generic", "g-1", "G1");
                QVERIFY(QDir().mkpath(qmlEnv.path() + "/locA2"));
                Backend seed2(qmlEnv.path() + "/seed2_reg.db", nullptr, false);
                QVERIFY(seed2.addPack("s2", "S2", "", sharedUp, locA2, "", "", ""));
                seed2.selectPack("s2");
                QVERIFY(!seed2.saveLocalEntry("gpu", "device", "Replacement GPU", "S", "Wrong target", "device", "", "", "", true, false).isEmpty());
            }

            QQmlApplicationEngine engine;
            engine.rootContext()->setContextProperty("translator", &translator);
            engine.rootContext()->setContextProperty("theme", &theme);
            engine.rootContext()->setContextProperty("backend", &f10B);
            engine.rootContext()->setContextProperty("initialTab", QString("local"));
            engine.load(QUrl("qrc:/Main.qml"));
            QVERIFY(!engine.rootObjects().isEmpty());
            auto *win = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
            QVERIFY(win);
            QVERIFY(QTest::qWaitForWindowExposed(win));

            // F29: Open archived entry 'arch-1', make dirty edit, search 'nomatch' -> Archive/Restore stays 'Restore' and disabled!
            f10B.setLocalKindFilter("archived");
            f10B.selectLocal(archId);
            QMetaObject::invokeMethod(win, "loadLocalEditorFromSelection");
            win->setProperty("editTitle", QString("Dirty Archived"));
            win->setProperty("editDirty", true);
            f10B.setLocalSearch("zzz-nomatch-f29");
            QTRY_COMPARE(f10B.selectedLocalId(), QString());
            auto *archBtn = item(win->contentItem(), "archiveLocalBtn");
            QVERIFY(archBtn);
            QCOMPARE(archBtn->property("text").toString(), QString("Restore"));
            QCOMPARE(archBtn->property("enabled").toBool(), false);
            f10B.setLocalSearch("");
            f10B.setLocalKindFilter("all");
            win->setProperty("editDirty", false);
            f10B.selectLocal("gpu");
            QMetaObject::invokeMethod(win, "loadLocalEditorFromSelection");

            // F10: Start rebuild, dirty editor, mutate registry row to locA2 while running, verify save writes to locA1 (deferred reload).
            win->setProperty("editTitle", QString("Dirty Local Edit"));
            win->setProperty("editDirty", true);
            f10B.runDiscoverSave();
            QVERIFY(f10B.busy());
            {
                const QString cname = "mutate_reg_f10";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(f10Reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare("UPDATE packs SET local_db = ? WHERE id = 'pack-a'");
                    q.addBindValue(locA2);
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QTRY_VERIFY(!f10B.busy());
            // Active DB must NOT have switched to locA2 while dirty!
            QCOMPARE(f10B.activeLocalDb(), locA1);
            QVariant saveRet;
            QVERIFY(QMetaObject::invokeMethod(win, "saveCurrentLocal", Q_RETURN_ARG(QVariant, saveRet)));
            QVERIFY(saveRet.toBool());
            // After saving and clearing dirty, deferred reload switches to locA2!
            QTRY_COMPARE(f10B.activeLocalDb(), locA2);
            QCOMPARE(f10B.selectedLocal().value("title").toString(), QString("Replacement GPU"));
            // And locA1 received the dirty save!
            {
                const QString cname = "chk_locA1_saved";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(locA1);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT title FROM local_entries WHERE id = 'gpu'"));
                    QVERIFY(q.next());
                    QCOMPARE(q.value(0).toString(), QString("Dirty Local Edit"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QCoreApplication::removeTranslator(&translator);
        }
    }

    void round5ConvergenceAndParity() {
        IsolatedEnvGuard env;
        const QString genericUp = env.path() + "/generic_up.db";
        createSyntheticUpstreamDb(genericUp, "", "Generic", "g-1", "G1");

        // F8: Recognized index name idx_local_kind_active with wrong target/columns (UNIQUE on local_meta(value)) is rejected and 'keep-me' survives!
        {
            const QString idxDir = env.path() + "/f8_idx";
            const QString idxLoc = idxDir + "/local.db";
            QVERIFY(QDir().mkpath(idxDir));
            const QString cname = "seed_bad_idx";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(idxLoc);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"));
                QVERIFY(q.exec("CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override','device','env','logbook')), "
                               "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                               "source_slug TEXT NOT NULL DEFAULT '', relation TEXT NOT NULL DEFAULT '' CHECK (relation IN ('','override','clone','note')), "
                               "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)"));
                QVERIFY(q.exec("CREATE UNIQUE INDEX idx_local_kind_active ON local_meta(value)"));
                QVERIFY(q.exec("INSERT INTO local_meta VALUES ('keep-me', '1')"));
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
            Backend b(env.path() + "/f8_idx_reg.db", nullptr, false);
            QVERIFY(b.addPack("badidx", "BadIdx", "", genericUp, idxLoc, "", "", ""));
            b.selectPack("badidx");
            QVERIFY(!b.packStatus().value("localIntegrityOk").toBool());
            QVERIFY(b.lastError().contains("idx_local_kind_active"));
            {
                const QString chkName = "chk_bad_idx_kept";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", chkName);
                    db.setDatabaseName(idxLoc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT key, value FROM local_meta WHERE key = 'keep-me'"));
                    QVERIFY(q.next());
                    QCOMPARE(q.value(1).toString(), QString("1"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(chkName);
            }
        }

        // G11: Registry with unexpected extra index packs(name) is rejected without mutating registry.db.
        {
            const QString badReg = env.path() + "/extra_idx_reg.db";
            {
                const QString cname = "seed_reg_idx";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(badReg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE packs (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                                   "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                                   "pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '', "
                                   "upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"));
                    QVERIFY(q.exec("CREATE INDEX idx_extra_packs_name ON packs(name)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend rb(badReg, nullptr, false);
            QVERIFY(rb.lastError().contains("unexpected index"));
        }

        // F13: Ordinary non-FTS5 problems_fts AND orphaned problem_id in problems_fts are both rejected as degraded.
        {
            const QString fakeFtsUp = env.path() + "/fake_fts_up.db";
            {
                const QString cname = "seed_fake_fts_up";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(fakeFtsUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"));
                    QVERIFY(q.exec("INSERT INTO meta VALUES ('schema_version', '1')"));
                    QVERIFY(q.exec("CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT NOT NULL)"));
                    QVERIFY(q.exec("CREATE TABLE problems (id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT, "
                                   "symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT, severity TEXT, frequency TEXT, "
                                   "danger TEXT, audit_status TEXT, audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT)"));
                    QVERIFY(q.exec("CREATE TABLE problem_tags (problem_id INTEGER, tag TEXT, PRIMARY KEY (problem_id, tag))"));
                    QVERIFY(q.exec("CREATE TABLE problem_sources (problem_id INTEGER, url TEXT)"));
                    QVERIFY(q.exec("CREATE TABLE problems_fts (title, symptom, cause, fix, tags, problem_id)"));
                    QVERIFY(q.exec("INSERT INTO problems VALUES (1, 's1', 'Kernel bug', 'boot', 'Panic', '', 'Fix', '', 'high', 'common', '', 'ok', 'high', '', '', '')"));
                    QVERIFY(q.exec("INSERT INTO problem_sources VALUES (1, 'https://example.invalid/source/1')"));
                    QVERIFY(q.exec("INSERT INTO problems_fts VALUES ('Kernel bug', 'Panic', '', 'Fix', '', 1)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            const QString orphanFtsUp = env.path() + "/orphan_fts_up.db";
            {
                const QString cname = "seed_orphan_fts_up";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(orphanFtsUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"));
                    QVERIFY(q.exec("INSERT INTO meta VALUES ('schema_version', '1')"));
                    QVERIFY(q.exec("CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT NOT NULL)"));
                    QVERIFY(q.exec("CREATE TABLE problems (id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT, "
                                   "symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT, severity TEXT, frequency TEXT, "
                                   "danger TEXT, audit_status TEXT, audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT)"));
                    QVERIFY(q.exec("CREATE TABLE problem_tags (problem_id INTEGER, tag TEXT, PRIMARY KEY (problem_id, tag))"));
                    QVERIFY(q.exec("CREATE TABLE problem_sources (problem_id INTEGER, url TEXT)"));
                    QVERIFY(q.exec("CREATE VIRTUAL TABLE problems_fts USING fts5(symptom, title, cause, fix, tags, problem_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\")"));
                    QVERIFY(q.exec("INSERT INTO problems VALUES (1, 's1', 'Kernel bug', 'boot', 'Panic', '', 'Fix', '', 'high', 'common', '', 'ok', 'high', '', '', '')"));
                    QVERIFY(q.exec("INSERT INTO problem_sources VALUES (1, 'https://example.invalid/source/1')"));
                    QVERIFY(q.exec("INSERT INTO problems_fts VALUES ('Panic', 'Kernel bug', '', 'Fix', '', 999)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend b(env.path() + "/f13_reg.db", nullptr, false);
            QVERIFY(b.addPack("fakefts", "FakeFts", "", fakeFtsUp, env.path() + "/ff/local.db", "", "", ""));
            b.selectPack("fakefts");
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());

            QVERIFY(b.addPack("orphanfts", "OrphanFts", "", orphanFtsUp, env.path() + "/of/local.db", "", "", ""));
            b.selectPack("orphanfts");
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());
        }

        // F27: Body-only edit preserves unchanged stored title whitespace, supersedes whitespace, and empty tags.
        {
            const QString f27Loc = env.path() + "/f27/local.db";
            QVERIFY(QDir().mkpath(env.path() + "/f27"));
            {
                const QString cname = "seed_f27_loc";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(f27Loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"));
                    QVERIFY(q.exec("INSERT INTO local_meta VALUES ('schema_version', '2'), ('fts_rowid_synced', '1'), ('storage_mode', 'sqlite')"));
                    QVERIFY(q.exec("CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override','device','env','logbook')), "
                                   "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                                   "source_slug TEXT NOT NULL DEFAULT '', relation TEXT NOT NULL DEFAULT '' CHECK (relation IN ('','override','clone','note')), "
                                   "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)"));
                    QVERIFY(q.exec("CREATE INDEX idx_local_kind_active ON local_entries(kind, active)"));
                    QVERIFY(q.exec("CREATE INDEX idx_local_source_slug ON local_entries(source_slug)"));
                    QVERIFY(q.exec("CREATE VIRTUAL TABLE local_fts USING fts5(title, summary, supersedes, tags, body, entry_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\")"));
                    QVERIFY(q.exec("INSERT INTO local_entries VALUES ('dev-ws', 'device', '  heading  ', '', 'orig body', '', '  before  ', '', '', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z', 1)"));
                    QVERIFY(q.exec("INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) VALUES (1, '  heading  ', '', '  before  ', '', 'orig body', 'dev-ws')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend b(env.path() + "/f27_reg.db", nullptr, false);
            QVERIFY(b.addPack("f27", "F27", "", genericUp, f27Loc, "", "", ""));
            b.selectPack("f27");
            QVERIFY(!b.saveLocalEntry("dev-ws", "device", "  heading  ", "", "updated body", "", "  before  ", "", "", false, false).isEmpty());
            QCOMPARE(b.selectedLocal().value("title").toString(), QString("  heading  "));
            QCOMPARE(b.selectedLocal().value("supersedes").toString(), QString("  before  "));
            QCOMPARE(b.selectedLocal().value("tags").toString(), QString(""));
            QCOMPARE(b.selectedLocal().value("body").toString(), QString("updated body"));
        }

        // F4 + F32 + G10: pack_id parity, cli_name mismatch, empty cli_path install.sh check, and build_config.pack_dir repo discovery.
        {
            IsolatedEnvGuard secEnv(false);
            const QString srcRepo = secEnv.path() + "/src-repo";
            QVERIFY(initMinimalGitRepo(srcRepo));
            const QString packRoot = secEnv.path() + "/packs/py-pack";
            QString upPy, cliPy;
            createPackRootWithCli(packRoot, "pypack", "PyPack", "py", "pycli", "#!/bin/sh\necho OK\n", &upPy, &cliPy);
            QVERIFY(write(packRoot + "/.skillpack-manifest.json",
                          QStringLiteral("{\"schema_version\":1,\"pack_id\":\"pypack\",\"build_config\":{\"pack_dir\":\"%1\"}}\n").arg(srcRepo).toUtf8()));
            const QString decoyCli = packRoot + "/py/scripts/other";
            QVERIFY(write(decoyCli, "#!/bin/sh\necho OTHER\n"));
            QFile::setPermissions(decoyCli, QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);

            QVERIFY(QDir().mkpath(secEnv.home() + "/.agents/skills"));
            QVERIFY(QFile::link(packRoot + "/py", secEnv.home() + "/.agents/skills/py"));

            // G10: Auto-discovery picks up build_config.pack_dir repo even when outside packRoot.
            Backend autoB(secEnv.path() + "/g10_reg.db", nullptr, true);
            QCOMPARE(autoB.packs().size(), 1);
            QCOMPARE(autoB.activePackId(), QString("pypack"));
            QCOMPARE(autoB.packStatus().value("repoDir").toString(), QFileInfo(srcRepo).canonicalFilePath());

            // F32: Empty explicit ID defaults to meta.pack_id; mismatched explicit ID is rejected.
            Backend b(secEnv.path() + "/f32_reg.db", nullptr, false);
            QVERIFY(!b.addPack("cpppack", "Wrong ID", "", upPy, secEnv.path() + "/l_bad/local.db", cliPy, "", "", "", packRoot));
            QVERIFY(b.lastError().contains("does not match"));
            QVERIFY(b.addPack("", "PyPack AutoId", "", upPy, secEnv.path() + "/l_ok/local.db", cliPy, "", "", "", packRoot));
            QCOMPARE(b.activePackId(), QString("pypack"));

            // F4: Registering unrelated executable scripts/other when meta.cli_name == pycli is rejected, and tampered row is degraded and refused by maintenance.
            const QString badCliReg = secEnv.path() + "/f4_badcli.db";
            {
                Backend badCliSeed(badCliReg, nullptr, false);
                QVERIFY(!badCliSeed.addPack("pypack", "PyPack", "", upPy, secEnv.path() + "/l_decoy/local.db", decoyCli, "", "", "", packRoot));
                QVERIFY(badCliSeed.lastError().contains("cli_name"));
                QVERIFY(badCliSeed.addPack("pypack", "PyPack", "", upPy, secEnv.path() + "/l_decoy/local.db", cliPy, "", "", "", packRoot));
            }
            QVERIFY(setPackColumnForTest(badCliReg, "pypack", "cli_path", decoyCli));
            Backend badCliB(badCliReg, nullptr, false);
            badCliB.selectPack("pypack");
            QCOMPARE(badCliB.packStatus().value("health").toString(), QString("degraded"));
            badCliB.runDiscoverSave();
            QVERIFY(!badCliB.busy());
            QVERIFY(badCliB.lastError().contains("cli_name"));
        }

        // F7: Deleting and recreating local.db on disk behind an open connection is detected by /proc/self/fd inode verification!
        {
            const QString f7Loc = env.path() + "/f7_swap/local.db";
            Backend f7B(env.path() + "/f7_reg.db", nullptr, false);
            QVERIFY(f7B.addPack("f7", "F7", "", genericUp, f7Loc, "", "", ""));
            f7B.selectPack("f7");
            QVERIFY(!f7B.saveLocalEntry("e1", "env", "T1", "S", "B1", "env", "", "", "", true, false).isEmpty());
            QVERIFY(QFile::remove(f7Loc));
            QVERIFY(write(f7Loc, ""));
            QCOMPARE(f7B.saveLocalEntry("e2", "env", "T2", "S", "B2", "env", "", "", "", true, false), QString());
            QVERIFY(!f7B.lastError().isEmpty());
        }

        // F10: Open Delete confirmation dialog captured target refuses deletion when maintenance switches active DB;
        //      external registration swap during runCheckUpdates refreshes active pack too.
        {
            IsolatedEnvGuard qmlEnv;
            Translator translator(qmlEnv.path() + "/language");
            QCoreApplication::installTranslator(&translator);
            Theme theme(qmlEnv.path());
            const QString r5Reg = qmlEnv.path() + "/r5_f10_reg.db";
            const QString packRoot = qmlEnv.path() + "/packs/a-pack";
            QString upA, cliA;
            createPackRootWithCli(
                packRoot, "pack-a", "Pack A", "pack-a", "pack-a-cli",
                "#!/bin/sh\n"
                "sleep 0.25\n"
                "echo '{\"update\":{\"state\":\"up-to-date\",\"remote_head\":\"123456\"}}'\n",
                &upA, &cliA);
            const QString locA1 = qmlEnv.path() + "/locA1/local.db";
            const QString locA2 = qmlEnv.path() + "/locA2/local.db";
            const QString locA3 = qmlEnv.path() + "/locA3/local.db";

            Backend b(r5Reg, nullptr, false);
            QVERIFY(b.addPack("pack-a", "Pack A", "", upA, locA1, cliA, "", "", "", packRoot));
            b.selectPack("pack-a");
            QVERIFY(!b.saveLocalEntry("gpu", "device", "Orig GPU", "S", "Body 1", "device", "", "", "", true, false).isEmpty());

            {
                const QString sup = qmlEnv.path() + "/sup.db";
                createSyntheticUpstreamDb(sup, "", "G", "g-1", "G1");
                Backend s2(qmlEnv.path() + "/s2.db", nullptr, false);
                QVERIFY(s2.addPack("s2", "S2", "", sup, locA2, "", "", ""));
                s2.selectPack("s2");
                QVERIFY(!s2.saveLocalEntry("gpu", "device", "Replacement GPU", "S", "Wrong target", "device", "", "", "", true, false).isEmpty());
                Backend s3(qmlEnv.path() + "/s3.db", nullptr, false);
                QVERIFY(s3.addPack("s3", "S3", "", sup, locA3, "", "", ""));
                s3.selectPack("s3");
                QVERIFY(!s3.saveLocalEntry("gpu", "device", "Check Reload GPU", "S", "Loc 3", "device", "", "", "", true, false).isEmpty());
            }

            QQmlApplicationEngine engine;
            engine.rootContext()->setContextProperty("translator", &translator);
            engine.rootContext()->setContextProperty("theme", &theme);
            engine.rootContext()->setContextProperty("backend", &b);
            engine.rootContext()->setContextProperty("initialTab", QString("local"));
            engine.load(QUrl("qrc:/Main.qml"));
            QVERIFY(!engine.rootObjects().isEmpty());
            auto *win = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
            QVERIFY(win);
            QVERIFY(QTest::qWaitForWindowExposed(win));
            b.selectLocal("gpu");
            QMetaObject::invokeMethod(win, "loadLocalEditorFromSelection");

            // 1. Start rebuild and open Delete confirmation for locA1/gpu.
            b.runDiscoverSave();
            QVERIFY(b.busy());
            auto *delBtn = item(win->contentItem(), "deleteLocalBtn");
            QVERIFY(delBtn);
            QMetaObject::invokeMethod(delBtn, "clicked");
            auto *delDlg = win->findChild<QObject *>("deleteConfirmDialog");
            QVERIFY(delDlg);
            QTRY_VERIFY(delDlg->property("opened").toBool());

            // 2. Externally swap registration to locA2 while dialog is open & rebuild runs.
            {
                const QString cname = "swap_f10_del";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(r5Reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare("UPDATE packs SET local_db = ? WHERE id = 'pack-a'");
                    q.addBindValue(locA2);
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.activeLocalDb(), locA2);

            // 3. Accept delete confirmation -> MUST fail cleanly and NOT delete locA2's 'gpu'!
            QMetaObject::invokeMethod(delDlg, "accept");
            QTRY_VERIFY(!delDlg->property("visible").toBool());
            QVERIFY(b.lastError().contains("Pack registration changed"));
            QCOMPARE(b.selectedLocal().value("title").toString(), QString("Replacement GPU"));

            // 4. External swap during runCheckUpdates() ALSO refreshes active pack to locA3!
            b.runCheckUpdates();
            QVERIFY(b.busy());
            {
                const QString cname = "swap_f10_chk";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(r5Reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare("UPDATE packs SET local_db = ? WHERE id = 'pack-a'");
                    q.addBindValue(locA3);
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.activeLocalDb(), locA3);
            QCOMPARE(b.selectedLocal().value("title").toString(), QString("Check Reload GPU"));

            QCoreApplication::removeTranslator(&translator);
        }
    }

    void round6ConvergenceAndParity() {
        IsolatedEnvGuard env;
        const QString genericUp = env.path() + "/r6_generic_up.db";
        createSyntheticUpstreamDb(genericUp, "", "Generic", "g-1", "G1");

        // UI F34 & Core F33: Absent upstream_db still validates manifest skill_name/cli_name and honors <ENV_PREFIX>_UPSTREAM_DB.
        {
            IsolatedEnvGuard f34Env;
            const QString packRoot = f34Env.path() + "/packs/py-pack";
            const QString skillDir = packRoot + "/py";
            QVERIFY(QDir().mkpath(skillDir + "/scripts"));
            QVERIFY(write(packRoot + "/.skillpack-manifest.json",
                          "{\"schema_version\":1,\"pack_id\":\"pypack\",\"skill_name\":\"py\",\"cli_name\":\"pycli\",\"env_prefix\":\"PYCLI\"}\n"));
            QVERIFY(write(packRoot + "/install.sh", "#!/bin/sh\nexit 0\n"));
            QFile::setPermissions(packRoot + "/install.sh", QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);
            const QString goodCli = skillDir + "/scripts/pycli";
            const QString decoyCli = skillDir + "/scripts/other";
            QVERIFY(write(goodCli, "#!/bin/sh\necho '{\"update\":{\"state\":\"up-to-date\"}}'\n"));
            QVERIFY(write(decoyCli, "#!/bin/sh\necho BAD\n"));
            QFile::setPermissions(goodCli, QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);
            QFile::setPermissions(decoyCli, QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);

            const QString missingUp = skillDir + "/data/upstream.db";
            const QString regPath = f34Env.path() + "/f34_reg.db";
            {
                Backend bSeed(regPath, nullptr, false);
                QVERIFY(!bSeed.addPack("pypack", "PyPack", "", missingUp, f34Env.path() + "/loc_decoy/local.db", decoyCli, "", "", "", packRoot));
                QVERIFY(bSeed.lastError().contains("cli_name"));
                QVERIFY(bSeed.addPack("pypack", "PyPack", "", missingUp, f34Env.path() + "/loc_decoy/local.db", goodCli, "", "", "", packRoot));
            }
            QVERIFY(setPackColumnForTest(regPath, "pypack", "cli_path", decoyCli));
            Backend b(regPath, nullptr, false);
            b.selectPack("pypack");
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            b.runDiscoverSave();
            QVERIFY(!b.busy());
            QVERIFY(b.lastError().contains("cli_name"));

            // Override upstream.db via <ENV_PREFIX>_UPSTREAM_DB and switch to valid cli_name.
            QVERIFY(QDir().mkpath(f34Env.home() + "/.local/bin"));
            QVERIFY(QFile::link(goodCli, f34Env.home() + "/.local/bin/pycli"));
            const QString envUp = f34Env.path() + "/override_up.db";
            createSyntheticUpstreamDb(envUp, "pypack", "PyPack", "py-1", "Py 1");
            {
                const QString cname = "seed_f34_env_meta";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(envUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('skill_name', 'py'), ('cli_name', 'pycli'), ('env_prefix', 'PYCLI')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            qputenv("PYCLI_UPSTREAM_DB", envUp.toUtf8());
            QVERIFY(b.addPack("pypack", "PyPack", "", envUp, f34Env.path() + "/loc_ok/local.db", goodCli, "", "", "", packRoot));
            b.selectPack("pypack");
            QCOMPARE(b.packStatus().value("health").toString(), QString("healthy"));
            qunsetenv("PYCLI_UPSTREAM_DB");
        }

        // UI F37 + Core F36 + Core F39: Unicode 'Café' passes; partial FTS5 columns and foreign local_entries table fail.
        {
            const QString uniUp = env.path() + "/unicode_up.db";
            createSyntheticUpstreamDb(uniUp, "uni", "Unicode Pack", "cafe-1", QString::fromUtf8("Café"));
            const QString partUp = env.path() + "/partial_fts_up.db";
            {
                const QString cname = "seed_part_fts";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(partUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"));
                    QVERIFY(q.exec("INSERT INTO meta VALUES ('schema_version', '1')"));
                    QVERIFY(q.exec("CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT NOT NULL)"));
                    QVERIFY(q.exec("CREATE TABLE problems (id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT, "
                                   "symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT, severity TEXT, frequency TEXT, "
                                   "danger TEXT, audit_status TEXT, audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT)"));
                    QVERIFY(q.exec("CREATE TABLE problem_tags (problem_id INTEGER, tag TEXT, PRIMARY KEY (problem_id, tag))"));
                    QVERIFY(q.exec("CREATE TABLE problem_sources (problem_id INTEGER, url TEXT)"));
                    QVERIFY(q.exec("CREATE VIRTUAL TABLE problems_fts USING fts5(title, problem_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\")"));
                    QVERIFY(q.exec("INSERT INTO problems VALUES (1, 's1', 'Title', 'cat', 'Sym', '', 'Fix', '', 'low', 'rare', '', 'ok', 'high', '', '', '')"));
                    QVERIFY(q.exec("INSERT INTO problem_sources VALUES (1, 'https://example.invalid/source/1')"));
                    QVERIFY(q.exec("INSERT INTO problems_fts VALUES ('Title', 1)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            const QString foreignUp = env.path() + "/foreign_tbl_up.db";
            createSyntheticUpstreamDb(foreignUp, "frgn", "Foreign", "f-1", "F1");
            {
                const QString cname = "seed_foreign_tbl";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(foreignUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE local_entries (id TEXT PRIMARY KEY)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            Backend b(env.path() + "/f37_reg.db", nullptr, false);
            QVERIFY(b.addPack("uni", "Unicode", "", uniUp, env.path() + "/u_loc/local.db", "", "", ""));
            b.selectPack("uni");
            QVERIFY(b.packStatus().value("upstreamSchemaOk").toBool());
            QCOMPARE(b.packStatus().value("health").toString(), QString("healthy"));

            QVERIFY(b.addPack("part", "Partial", "", partUp, env.path() + "/p_loc/local.db", "", "", ""));
            b.selectPack("part");
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));

            QVERIFY(b.addPack("frgn", "Foreign", "", foreignUp, env.path() + "/f_loc/local.db", "", "", ""));
            b.selectPack("frgn");
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
        }

        // UI F38 + UI G14: Deleting active WAL sidecar behind open connection is detected explicitly.
        {
            const QString f38Loc = env.path() + "/f38_wal/local.db";
            Backend b(env.path() + "/f38_reg.db", nullptr, false);
            QVERIFY(b.addPack("f38", "F38", "", genericUp, f38Loc, "", "", ""));
            b.selectPack("f38");
            QVERIFY(!b.saveLocalEntry("e1", "env", "T1", "S", "B1", "env", "", "", "", true, false).isEmpty());
            QVERIFY(QFileInfo::exists(f38Loc + "-wal"));
            QVERIFY(QFile::remove(f38Loc + "-wal"));
            QCOMPARE(b.saveLocalEntry("e2", "env", "T2", "S", "B2", "env", "", "", "", true, false), QString());
            QVERIFY(b.lastError().contains("deleted sidecar descriptor"));
        }

        // UI F41 & UI F43: Quoted index SQL accepted; SQL NULL summary/tags/supersedes preserved on body-only edit.
        {
            const QString f41Loc = env.path() + "/f41/local.db";
            QVERIFY(QDir().mkpath(env.path() + "/f41"));
            {
                const QString cname = "seed_f41_f43";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(f41Loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"));
                    QVERIFY(q.exec("INSERT INTO local_meta VALUES ('schema_version', '2'), ('fts_rowid_synced', '1'), ('storage_mode', 'sqlite')"));
                    QVERIFY(q.exec("CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override','device','env','logbook')), "
                                   "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                                   "source_slug TEXT NOT NULL DEFAULT '', relation TEXT NOT NULL DEFAULT '' CHECK (relation IN ('','override','clone','note')), "
                                   "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)"));
                    QVERIFY(q.exec("CREATE INDEX idx_local_kind_active ON \"local_entries\"(kind, active)"));
                    QVERIFY(q.exec("CREATE INDEX idx_local_source_slug ON \"local_entries\"(\"source_slug\")"));
                    QVERIFY(q.exec("CREATE VIRTUAL TABLE local_fts USING fts5(title, summary, supersedes, tags, body, entry_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\")"));
                    QVERIFY(q.exec("INSERT INTO local_entries VALUES ('null-row', 'env', 'Title', NULL, 'orig body', NULL, NULL, '', '', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z', 1)"));
                    QVERIFY(q.exec("INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) VALUES (1, 'Title', '', '', '', 'orig body', 'null-row')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend b(env.path() + "/f41_reg.db", nullptr, false);
            QVERIFY(b.addPack("f41", "F41", "", genericUp, f41Loc, "", "", ""));
            b.selectPack("f41");
            QVERIFY(b.packStatus().value("localIntegrityOk").toBool());
            QVERIFY(!b.saveLocalEntry("null-row", "env", "Title", "", "updated body", "", "", "", "", false, false).isEmpty());
            {
                const QString cname = "chk_f43_null";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(f41Loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT summary IS NULL, tags IS NULL, supersedes IS NULL, body FROM local_entries WHERE id = 'null-row'"));
                    QVERIFY(q.next());
                    QCOMPARE(q.value(0).toInt(), 1);
                    QCOMPARE(q.value(1).toInt(), 1);
                    QCOMPARE(q.value(2).toInt(), 1);
                    QCOMPARE(q.value(3).toString(), QString("updated body"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
        }

        // Core F31: Auto-discovery walks >6 parent directories to detect .git repo root.
        {
            IsolatedEnvGuard gitEnv(false);
            const QString repoTop = gitEnv.path() + "/deep_repo";
            const QString deepPackDir = repoTop + "/d1/d2/d3/d4/d5/d6/d7/d8/pack_src";
            QVERIFY(initMinimalGitRepo(repoTop));
            QVERIFY(QDir().mkpath(deepPackDir));
            const QString packRoot = gitEnv.path() + "/packs/deep-pack";
            QString upDeep, cliDeep;
            createPackRootWithCli(packRoot, "deep", "Deep", "deep", "deepcli", "#!/bin/sh\necho OK\n", &upDeep, &cliDeep);
            QVERIFY(write(packRoot + "/.skillpack-manifest.json",
                          QStringLiteral("{\"schema_version\":1,\"pack_id\":\"deep\",\"build_config\":{\"pack_dir\":\"%1\"}}\n").arg(deepPackDir).toUtf8()));
            QVERIFY(QDir().mkpath(gitEnv.home() + "/.agents/skills"));
            QVERIFY(QFile::link(packRoot + "/deep", gitEnv.home() + "/.agents/skills/deep"));
            Backend b(gitEnv.path() + "/f31_reg.db", nullptr, true);
            QCOMPARE(b.packs().size(), 1);
            QCOMPARE(b.packStatus().value("repoDir").toString(), QFileInfo(repoTop).canonicalFilePath());
        }

        // Core F32 & UI G13: Concurrent external registry insert caught under regLock; ANALYZE-only DB rejected as registry.
        {
            const QString sharedReg = env.path() + "/conc_reg.db";
            const QString sharedLoc = env.path() + "/conc_loc/local.db";
            const QString up1 = env.path() + "/c_up1.db";
            const QString up2 = env.path() + "/c_up2.db";
            createSyntheticUpstreamDb(up1, "c1", "C1", "c1-1", "C1");
            createSyntheticUpstreamDb(up2, "c2", "C2", "c2-1", "C2");
            Backend b1(sharedReg, nullptr, false);
            Backend b2(sharedReg, nullptr, false);
            QVERIFY(b2.addPack("c2", "C2", "", up2, sharedLoc, "", "", ""));
            QVERIFY(!b1.addPack("c1", "C1", "", up1, sharedLoc, "", "", ""));
            QVERIFY(b1.lastError().contains("cross-pack"));

            const QString analyzeOnlyReg = env.path() + "/analyze_only_reg.db";
            {
                const QString cname = "seed_analyze_only";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(analyzeOnlyReg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE tmp_t(x INTEGER)"));
                    QVERIFY(q.exec("INSERT INTO tmp_t VALUES (1)"));
                    QVERIFY(q.exec("ANALYZE"));
                    QVERIFY(q.exec("DROP TABLE tmp_t"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend bBad(analyzeOnlyReg, nullptr, false);
            QVERIFY(bBad.lastError().contains("packs"));
        }

        // UI F35: Open Delete dialog verifies both live DB (dev, ino) AND updated_at against concurrent replacement/mutation.
        {
            IsolatedEnvGuard qmlEnv;
            Translator translator(qmlEnv.path() + "/language");
            QCoreApplication::installTranslator(&translator);
            Theme theme(qmlEnv.path());
            const QString regPath = qmlEnv.path() + "/f35_reg.db";
            const QString up = qmlEnv.path() + "/f35_up.db";
            const QString loc = qmlEnv.path() + "/f35_loc/local.db";
            createSyntheticUpstreamDb(up, "f35", "F35", "f35-1", "F35");
            Backend b(regPath, nullptr, false);
            QVERIFY(b.addPack("f35", "F35", "", up, loc, "", "", ""));
            b.selectPack("f35");
            QVERIFY(!b.saveLocalEntry("gpu", "device", "Orig", "S", "Body", "gpu", "", "", "", true, false).isEmpty());

            QQmlApplicationEngine engine;
            engine.rootContext()->setContextProperty("translator", &translator);
            engine.rootContext()->setContextProperty("theme", &theme);
            engine.rootContext()->setContextProperty("backend", &b);
            engine.rootContext()->setContextProperty("initialTab", QString("local"));
            engine.load(QUrl("qrc:/Main.qml"));
            QVERIFY(!engine.rootObjects().isEmpty());
            auto *win = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
            QVERIFY(win);
            QVERIFY(QTest::qWaitForWindowExposed(win));
            b.selectLocal("gpu");
            QMetaObject::invokeMethod(win, "loadLocalEditorFromSelection");

            // Case A: Same-path DB file replacement with identical updated_at -> caught by (dev, ino) identity!
            auto *delBtn = item(win->contentItem(), "deleteLocalBtn");
            QVERIFY(delBtn);
            QMetaObject::invokeMethod(delBtn, "clicked");
            auto *delDlg = win->findChild<QObject *>("deleteConfirmDialog");
            QVERIFY(delDlg);
            QTRY_VERIFY(delDlg->property("opened").toBool());

            const QString origUpdated = b.selectedLocal().value("updatedAt").toString();
            const QString replLoc = qmlEnv.path() + "/repl/local.db";
            {
                Backend bRepl(qmlEnv.path() + "/repl_reg.db", nullptr, false);
                QVERIFY(bRepl.addPack("f35", "F35", "", up, replLoc, "", "", ""));
                bRepl.selectPack("f35");
                QVERIFY(!bRepl.saveLocalEntry("gpu", "device", "Replaced", "S", "Body", "gpu", "", "", "", true, false).isEmpty());
                const QString cname = "force_same_ts";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(replLoc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare("UPDATE local_entries SET updated_at = ? WHERE id = 'gpu'");
                    q.addBindValue(origUpdated);
                    QVERIFY(q.exec());
                    QVERIFY(q.exec("PRAGMA wal_checkpoint(TRUNCATE)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QVERIFY(QFile::remove(loc));
            QFile::remove(loc + "-wal");
            QFile::remove(loc + "-shm");
            QVERIFY(QFile::copy(replLoc, loc));
            QFile::setPermissions(loc, QFile::ReadOwner | QFile::WriteOwner);

            QMetaObject::invokeMethod(delDlg, "accept");
            QTRY_VERIFY(!delDlg->property("visible").toBool());
            QVERIFY(b.lastError().contains("replaced") || b.lastError().contains("inode") || b.lastError().contains("unlinked"));

            // Verify row in replacement DB survived!
            {
                const QString cname = "chk_repl_kept";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT title FROM local_entries WHERE id = 'gpu'"));
                    QVERIFY(q.next());
                    QCOMPARE(q.value(0).toString(), QString("Replaced"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            // Case B: External updated_at mutation on live DB -> caught by updated_at check!
            b.refreshAll();
            b.selectLocal("gpu");
            QMetaObject::invokeMethod(win, "loadLocalEditorFromSelection");
            QMetaObject::invokeMethod(delBtn, "clicked");
            QTRY_VERIFY(delDlg->property("opened").toBool());
            {
                const QString cname = "mutate_ts";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE local_entries SET updated_at = '2099-01-01T00:00:00Z' WHERE id = 'gpu'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QMetaObject::invokeMethod(delDlg, "accept");
            QTRY_VERIFY(!delDlg->property("visible").toBool());
            QVERIFY(b.lastError().contains("changed since delete confirmation opened"));
            QCoreApplication::removeTranslator(&translator);
        }
    }

    void round7ConvergenceAndParity() {
        IsolatedEnvGuard env;

        // UI F45 + UI F51 + UI F46: Rendered manifest (build_config.pack: null + pack_path) verifies identity even
        // when upstream.db is missing, derives _3D_TOOL, accepts >64-char env prefix, and /bin/bash does NOT bypass CLI check.
        {
            IsolatedEnvGuard f45Env;
            const QString packRoot = f45Env.path() + "/packs/3d-pack";
            const QString skillDir = packRoot + "/3d-tool";
            const QString packJson = f45Env.path() + "/pack.json";
            QVERIFY(QDir().mkpath(skillDir + "/scripts"));
            QVERIFY(write(packJson, "{\"pack_id\":\"3d-pack\",\"skill_name\":\"3d-tool\",\"cli_name\":\"3d-tool\"}\n"));
            QVERIFY(write(packRoot + "/.skillpack-manifest.json",
                          QStringLiteral("{\"schema_version\":1,\"build_config\":{\"pack\":null,\"pack_path\":\"%1\"}}\n")
                              .arg(packJson).toUtf8()));
            QVERIFY(write(packRoot + "/install.sh", "#!/bin/sh\nexit 0\n"));
            QFile::setPermissions(packRoot + "/install.sh", QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);
            const QString goodCli = skillDir + "/scripts/3d-tool";
            QVERIFY(write(goodCli, "#!/bin/sh\necho '{\"update\":{\"state\":\"up-to-date\"}}'\n"));
            QFile::setPermissions(goodCli, QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);

            const QString envUp = f45Env.path() + "/3d_override_up.db";
            createSyntheticUpstreamDb(envUp, "3d-pack", "3D Tool", "3d-1", "3D");
            {
                const QString cname = "seed_3d_meta";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(envUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('skill_name', '3d-tool'), ('cli_name', '3d-tool')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            qputenv("_3D_TOOL_UPSTREAM_DB", envUp.toUtf8());

            // F45: Registering when upstream.db doesn't exist yet at missingUp still verifies identity via pack_path + _3D_TOOL!
            const QString missingUp = skillDir + "/data/upstream.db";
            Backend bMissing(f45Env.path() + "/f45_missing_reg.db", nullptr, false);
            QVERIFY(bMissing.addPack("3d-pack", "3D Tool", "", missingUp, f45Env.path() + "/l_miss/local.db", goodCli, "", "", "", packRoot));
            bMissing.selectPack("3d-pack");
            bMissing.runDiscoverSave();
            QTRY_VERIFY(!bMissing.busy());
            QCOMPARE(bMissing.lastError(), QString());

            // F45 + F46: Ordinary /bin/bash CLI registration is rejected, and tampered row does NOT bypass verifyRegisteredCliPath!
            const QString bashReg = f45Env.path() + "/f46_bash_reg.db";
            {
                Backend bBashSeed(bashReg, nullptr, false);
                QVERIFY(!bBashSeed.addPack("3d-pack", "3D Tool", "", envUp, f45Env.path() + "/l_bash/local.db", "/bin/bash", "", "", "", packRoot));
                QVERIFY(bBashSeed.lastError().contains("scripts/"));
                QVERIFY(bBashSeed.addPack("3d-pack", "3D Tool", "", envUp, f45Env.path() + "/l_bash/local.db", goodCli, "", "", "", packRoot));
            }
            QVERIFY(setPackColumnForTest(bashReg, "3d-pack", "cli_path", "/bin/bash"));
            Backend bBash(bashReg, nullptr, false);
            bBash.selectPack("3d-pack");
            bBash.runDiscoverSave();
            QVERIFY(!bBash.busy());
            QVERIFY(bBash.lastError().contains("scripts/"));

            // Legitimate pack + runReinstallRouters (isVerifiedInstaller=true) succeeds.
            Backend bOk(f45Env.path() + "/f45_ok_reg.db", nullptr, false);
            QVERIFY(bOk.addPack("3d-pack", "3D Tool", "", envUp, f45Env.path() + "/l_ok/local.db", goodCli, "", "", "", packRoot));
            bOk.selectPack("3d-pack");
            bOk.runReinstallRouters();
            QTRY_VERIFY(!bOk.busy());
            QCOMPARE(bOk.lastError(), QString());
            qunsetenv("_3D_TOOL_UPSTREAM_DB");

            // UI F51: >64-char env_prefix accepted and propagated!
            const QString longPrefix = "VERYLONG_" + QString(70, 'X') + "_PFX";
            const QString longUp = f45Env.path() + "/long_pfx_up.db";
            createSyntheticUpstreamDb(longUp, "3d-pack", "3D Tool", "3d-1", "3D");
            {
                const QString cname = "seed_long_pfx_meta";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(longUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare("INSERT OR REPLACE INTO meta VALUES ('skill_name', '3d-tool'), ('cli_name', '3d-tool'), ('env_prefix', ?)");
                    q.addBindValue(longPrefix);
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            qputenv((longPrefix + "_UPSTREAM_DB").toUtf8().constData(), longUp.toUtf8());
            Backend bLongPfx(f45Env.path() + "/f51_reg.db", nullptr, false);
            QVERIFY(bLongPfx.addPack("3d-pack", "3D Tool", "", longUp, f45Env.path() + "/l_lp/local.db", goodCli, "", "", "", packRoot));
            bLongPfx.selectPack("3d-pack");
            QCOMPARE(bLongPfx.packStatus().value("health").toString(), QString("incomplete-install"));  // upstreamOk & cliOk both true!
            QVERIFY(bLongPfx.upstreamHealthy());
            qunsetenv((longPrefix + "_UPSTREAM_DB").toUtf8().constData());
        }

        // UI F47: Same-second edit (identical updated_at, changed body) + empty digest/identity rejected by deleteLocalEntryForPackVerified.
        {
            IsolatedEnvGuard qmlEnv;
            Translator translator(qmlEnv.path() + "/language");
            QCoreApplication::installTranslator(&translator);
            Theme theme(qmlEnv.path());
            const QString regPath = qmlEnv.path() + "/f47_reg.db";
            const QString up = qmlEnv.path() + "/f47_up.db";
            const QString loc = qmlEnv.path() + "/f47_loc/local.db";
            createSyntheticUpstreamDb(up, "f47", "F47", "f47-1", "F47");
            Backend b(regPath, nullptr, false);
            QVERIFY(b.addPack("f47", "F47", "", up, loc, "", "", ""));
            b.selectPack("f47");
            QVERIFY(!b.saveLocalEntry("r6probe", "env", "Probe", "S", "before", "env", "", "", "", true, false).isEmpty());
            const QString origTs = b.selectedLocal().value("updatedAt").toString();

            // Direct API rejects empty identity or empty digest.
            QVERIFY(!b.deleteLocalEntryForPackVerified("f47", up, loc, "", origTs, "abc", "r6probe"));
            QVERIFY(b.lastError().contains("digest"));
            QVERIFY(!b.deleteLocalEntryForPackVerified("f47", up, loc, b.activeLocalDbIdentity(), origTs, "", "r6probe"));
            QVERIFY(b.lastError().contains("digest"));

            QQmlApplicationEngine engine;
            engine.rootContext()->setContextProperty("translator", &translator);
            engine.rootContext()->setContextProperty("theme", &theme);
            engine.rootContext()->setContextProperty("backend", &b);
            engine.rootContext()->setContextProperty("initialTab", QString("local"));
            engine.load(QUrl("qrc:/Main.qml"));
            QVERIFY(!engine.rootObjects().isEmpty());
            auto *win = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
            QVERIFY(win);
            QVERIFY(QTest::qWaitForWindowExposed(win));
            b.selectLocal("r6probe");
            QMetaObject::invokeMethod(win, "loadLocalEditorFromSelection");

            auto *delBtn = item(win->contentItem(), "deleteLocalBtn");
            QVERIFY(delBtn);
            QMetaObject::invokeMethod(delBtn, "clicked");
            auto *delDlg = win->findChild<QObject *>("deleteConfirmDialog");
            QVERIFY(delDlg);
            QTRY_VERIFY(delDlg->property("opened").toBool());

            // External edit keeping the EXACT SAME updated_at timestamp!
            {
                const QString cname = "same_sec_edit";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare("UPDATE local_entries SET body = 'after', updated_at = ? WHERE id = 'r6probe'");
                    q.addBindValue(origTs);
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            QMetaObject::invokeMethod(delDlg, "accept");
            QTRY_VERIFY(!delDlg->property("visible").toBool());
            QVERIFY(b.lastError().contains("changed since delete confirmation opened"));
            QCoreApplication::removeTranslator(&translator);
        }

        // Core F44: Mismatched/unhealthy upstream disables upstream browsing/cloning and rejects upstream-derived drafts while keeping local editing working.
        {
            const QString mismatchUp = env.path() + "/mismatch_up.db";
            createSyntheticUpstreamDb(mismatchUp, "other-pack", "Other", "other-1", "Other 1");
            const QString f44Reg = env.path() + "/f44_reg.db";
            // Bypass addPack meta mismatch by seeding registry row (simulating externally swapped upstream.db).
            {
                const QString cname = "seed_f44_reg";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(f44Reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE packs (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                                   "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                                   "pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '', "
                                   "upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"));
                    q.prepare("INSERT INTO packs VALUES ('my-pack', 'My Pack', '', ?, ?, '', '', '', '', '', '2026-12-15T00:00:00Z')");
                    q.addBindValue(mismatchUp);
                    q.addBindValue(env.path() + "/f44_loc/local.db");
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend b(f44Reg, nullptr, false);
            QCOMPARE(b.activePackId(), QString("my-pack"));
            QVERIFY(!b.upstreamHealthy());
            QCOMPARE(b.upstreamItems().size(), 0);
            QVERIFY(b.selectedUpstream().isEmpty());
            QVERIFY(b.draftFromUpstream("corpus:other-1", "override").isEmpty());
            // Upstream-derived draft blocked:
            QCOMPARE(b.saveLocalEntry("", "override", "Bad Override", "S", "Body", "override", "other-1", "other-1", "override", true, false), QString());
            QVERIFY(b.lastError().contains("pack_id") || b.lastError().contains("unhealthy"));
            QCOMPARE(b.saveLocalEntry("", "logbook", "Bad Clone", "S", "Body", "clone", "", "", "clone", true, false), QString());
            QVERIFY(b.lastError().contains("pack_id") || b.lastError().contains("unhealthy"));
            // Independent local entry still works!
            QVERIFY(!b.saveLocalEntry("local-only", "device", "GPU", "S", "Independent body", "device", "", "", "", true, false).isEmpty());
        }

        // UI F48 + Core F5 + Core F39: 11-row tokenless prefix, single-char '猫', decomposed Unicode, and skill_sections content priority.
        {
            // 1. 11 rows (1..10 tokenless '---', row 11 'realmatch'), but empty FTS index -> REJECTED!
            const QString rows11Up = env.path() + "/rows11_up.db";
            createSyntheticUpstreamDb(rows11Up, "r11", "R11", "s1", "---");
            {
                const QString cname = "seed_rows11";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(rows11Up);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DELETE FROM problems"));
                    QVERIFY(q.exec("DELETE FROM problems_fts"));
                    for (int i = 1; i <= 10; ++i) {
                        q.prepare("INSERT INTO problems VALUES (?, ?, '---', 'boot-kernel', '---', '', '---', '', 'low', 'rare', '', 'ok', 'high', '', '', '')");
                        q.addBindValue(i);
                        q.addBindValue(QStringLiteral("s-%1").arg(i));
                        QVERIFY(q.exec());
                        q.prepare("INSERT INTO problem_sources VALUES (?, 'https://example.invalid/source/1')");
                        q.addBindValue(i);
                        QVERIFY(q.exec());
                        q.prepare("INSERT INTO problems_fts VALUES ('', '', '', '', '', ?)");
                        q.addBindValue(i);
                        QVERIFY(q.exec());
                    }
                    QVERIFY(q.exec("INSERT INTO problems VALUES (11, 's-11', 'Real', 'boot-kernel', 'realmatch', '', 'Fix', '', 'low', 'rare', '', 'ok', 'high', '', '', '')"));
                    QVERIFY(q.exec("INSERT INTO problem_sources VALUES (11, 'https://example.invalid/source/11')"));
                    QVERIFY(q.exec("INSERT INTO problems_fts VALUES ('', '', '', '', '', 11)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            // 2. Single-character '猫' unindexed -> REJECTED; decomposed 'cafe\u0301teria' + 'a\u0301b' + '猫' indexed -> ACCEPTED!
            const QString catBadUp = env.path() + "/cat_bad.db";
            createSyntheticUpstreamDb(catBadUp, "catb", "CatBad", "c1", QString::fromUtf8("猫"));
            {
                const QString cname = "seed_cat_bad";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(catBadUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE problems SET symptom = '---', cause = '', fix = '---'"));
                    QVERIFY(q.exec("DELETE FROM problems_fts"));
                    QVERIFY(q.exec("INSERT INTO problems_fts VALUES ('', '', '', '', '', 1)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            const QString decompOkUp = env.path() + "/decomp_ok.db";
            const QString decompStr = QString::fromUtf8("cafe\u0301teria a\u0301b 猫");
            createSyntheticUpstreamDb(decompOkUp, "decok", "DecompOk", "d1", decompStr);
            {
                const QString cname = "seed_decomp_ok";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(decompOkUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare("UPDATE problems SET symptom = ?, cause = '', fix = 'Fix'");
                    q.addBindValue(decompStr);
                    QVERIFY(q.exec());
                    QVERIFY(q.exec("DELETE FROM problems_fts"));
                    q.prepare("INSERT INTO problems_fts VALUES (?, ?, '', 'Fix', 'boot kernel', 1)");
                    q.addBindValue(decompStr);
                    q.addBindValue(decompStr);
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            // 3. skill_sections empty heading + unindexed body (with skill_name present) -> REJECTED!
            const QString secHiddenUp = env.path() + "/sec_hidden.db";
            createSyntheticUpstreamDb(secHiddenUp, "sech", "SecH", "sh1", "Valid problem");
            {
                const QString cname = "seed_sec_hidden";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(secHiddenUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE skill_sections SET heading = '', body = 'hiddenbody'"));
                    QVERIFY(q.exec("DELETE FROM skill_sections_fts"));
                    QVERIFY(q.exec("INSERT INTO skill_sections_fts VALUES ('', 'omarchy', 'SKILL.md', '', 'omarchy:SKILL.md#1')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            Backend b(env.path() + "/f48_reg.db", nullptr, false);
            QVERIFY(b.addPack("r11", "R11", "", rows11Up, env.path() + "/l_r11/local.db", "", "", ""));
            b.selectPack("r11");
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());

            QVERIFY(b.addPack("catb", "CatB", "", catBadUp, env.path() + "/l_catb/local.db", "", "", ""));
            b.selectPack("catb");
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());

            QVERIFY(b.addPack("decok", "DecOk", "", decompOkUp, env.path() + "/l_dec/local.db", "", "", ""));
            b.selectPack("decok");
            QVERIFY(b.packStatus().value("upstreamSchemaOk").toBool());

            QVERIFY(b.addPack("sech", "SecH", "", secHiddenUp, env.path() + "/l_sech/local.db", "", "", ""));
            b.selectPack("sech");
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());

            // UI F50: Registering second pack sharing another pack's upstream_db is rejected!
            const QString sharedUp50 = env.path() + "/f50_shared_up.db";
            createSyntheticUpstreamDb(sharedUp50, "", "Shared50", "s50", "Shared 50");
            QVERIFY(b.addPack("f50-a", "F50 A", "", sharedUp50, env.path() + "/l_50a/local.db", "", "", ""));
            QVERIFY(!b.addPack("f50-b", "F50 B", "", sharedUp50, env.path() + "/l_50b/local.db", "", "", ""));
            QVERIFY(b.lastError().contains("cross-pack"));
        }

        // UI F49: Registry replacement behind open Backend is caught by revalidateRegistryConnLocked in addPack/removePack.
        {
            const QString regPath = env.path() + "/f49_reg.db";
            const QString up1 = env.path() + "/f49_up1.db";
            const QString up2 = env.path() + "/f49_up2.db";
            createSyntheticUpstreamDb(up1, "f49-a", "A", "a1", "A1");
            createSyntheticUpstreamDb(up2, "f49-b", "B", "b1", "B1");
            Backend b(regPath, nullptr, false);
            QVERIFY(b.addPack("f49-a", "A", "", up1, env.path() + "/f49_la/local.db", "", "", ""));

            QVERIFY(QFile::remove(regPath));
            QFile::remove(regPath + "-wal");
            QFile::remove(regPath + "-shm");
            QVERIFY(write(regPath, "replaced"));
            QVERIFY(!b.addPack("f49-b", "B", "", up2, env.path() + "/f49_lb/local.db", "", "", ""));
            QVERIFY(b.lastError().contains("inode no longer matches") || b.lastError().contains("Active SQLite file descriptor"));
            QVERIFY(!b.removePack("f49-a"));
            QFile chk(regPath);
            QVERIFY(chk.open(QIODevice::ReadOnly));
            QCOMPARE(chk.readAll(), QByteArray("replaced"));
        }

        // UI F52: Deep fallback git discovery (>3 parent dirs) without build_config.pack_dir.
        {
            IsolatedEnvGuard deepEnv(false);
            const QString repoTop = deepEnv.path() + "/deep_fallback_repo";
            const QString skillDir = repoTop + "/a/b/c/d/packs/deep-fb/df";
            QVERIFY(initMinimalGitRepo(repoTop));
            QVERIFY(QDir().mkpath(skillDir + "/data"));
            const QString up = skillDir + "/data/upstream.db";
            createSyntheticUpstreamDb(up, "deep-fb", "DeepFB", "df-1", "DF1");
            QVERIFY(QDir().mkpath(deepEnv.home() + "/.agents/skills"));
            QVERIFY(QFile::link(skillDir, deepEnv.home() + "/.agents/skills/df"));
            Backend b(deepEnv.path() + "/f52_reg.db", nullptr, true);
            QCOMPARE(b.packs().size(), 1);
            QCOMPARE(b.packStatus().value("repoDir").toString(), QFileInfo(repoTop).canonicalFilePath());
        }
    }

    void round8ConvergenceAndParity() {
        IsolatedEnvGuard env;

        // UI F54: Symlink immediate parent of build_config.pack_path is rejected by full ancestry check.
        {
            const QString packRoot = env.path() + "/packs/sym-cfg-pack";
            const QString skillDir = packRoot + "/symcfg";
            const QString realCfgDir = env.path() + "/real_cfg_dir";
            const QString symCfgDir = env.path() + "/sym_cfg_dir";
            QVERIFY(QDir().mkpath(skillDir + "/scripts"));
            QVERIFY(QDir().mkpath(realCfgDir));
            QVERIFY(write(realCfgDir + "/pack.json", "{\"pack_id\":\"sym-cfg\",\"skill_name\":\"symcfg\",\"cli_name\":\"symcli\"}\n"));
            QVERIFY(QFile::link(realCfgDir, symCfgDir));
            QVERIFY(write(packRoot + "/.skillpack-manifest.json", "{\"schema_version\":1,\"pack_id\":\"sym-cfg\",\"skill_name\":\"symcfg\",\"cli_name\":\"symcli\"}\n"));
            QVERIFY(write(packRoot + "/install.sh", "#!/bin/sh\nexit 0\n"));
            QFile::setPermissions(packRoot + "/install.sh", QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);
            const QString cli = skillDir + "/scripts/symcli";
            QVERIFY(write(cli, "#!/bin/sh\necho OK\n"));
            QFile::setPermissions(cli, QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);

            const QString f54Reg = env.path() + "/f54_reg.db";
            const QString f54Loc = env.path() + "/f54_loc/local.db";
            {
                Backend bSeed(f54Reg, nullptr, false);
                QVERIFY(bSeed.addPack("sym-cfg", "SymCfg", "", skillDir + "/data/upstream.db", f54Loc, cli, "", "", "", packRoot));
            }
            QVERIFY(write(packRoot + "/.skillpack-manifest.json",
                          QStringLiteral("{\"schema_version\":1,\"build_config\":{\"pack\":null,\"pack_path\":\"%1/pack.json\"}}\n")
                              .arg(symCfgDir).toUtf8()));
            Backend b(f54Reg, nullptr, false);
            b.selectPack("sym-cfg");
            b.runDiscoverSave();
            QVERIFY(!b.busy());
            QVERIFY(b.lastError().contains("Unreadable or unsafe build_config.pack_path"));
        }

        // UI F55 + Core F44: Missing rendered pack_id fails health & cloning; in-place meta mutation before clone save is caught live!
        {
            const QString packRoot = env.path() + "/packs/r8-pack";
            QString upR8, cliR8;
            createPackRootWithCli(packRoot, "r8-pack", "R8 Pack", "r8", "r8cli", "#!/bin/sh\necho OK\n", &upR8, &cliR8);

            // Case A: strip pack_id from upstream.db while manifest declares "r8-pack" -> degraded & not upstreamHealthy.
            const QString strippedUp = env.path() + "/stripped_up.db";
            QVERIFY(QFile::copy(upR8, strippedUp));
            {
                const QString cname = "strip_pid_f55";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(strippedUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DELETE FROM meta WHERE key = 'pack_id'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            const QString f55PackRootA = env.path() + "/packs/r8-pack-a";
            QString upAUnused, cliA;
            createPackRootWithCli(f55PackRootA, "r8-pack", "R8 A", "r8", "r8cli", "#!/bin/sh\necho OK\n", &upAUnused, &cliA);
            qputenv("R8CLI_UPSTREAM_DB", strippedUp.toUtf8());
            const QString f55Reg = env.path() + "/f55_a_reg.db";
            {
                Backend bMissingPidSeed(f55Reg, nullptr, false);
                QVERIFY(!bMissingPidSeed.addPack("r8-pack", "R8 A", "", strippedUp, env.path() + "/f55_la/local.db", cliA, "", "", "", f55PackRootA));
                QVERIFY(bMissingPidSeed.addPack("r8-pack", "R8 A", "", upAUnused, env.path() + "/f55_la/local.db", cliA, "", "", "", f55PackRootA));
            }
            QVERIFY(setPackColumnForTest(f55Reg, "r8-pack", "upstream_db", strippedUp));
            Backend bMissingPid(f55Reg, nullptr, false);
            bMissingPid.selectPack("r8-pack");
            QVERIFY(!bMissingPid.upstreamHealthy());
            QCOMPARE(bMissingPid.packStatus().value("health").toString(), QString("degraded"));
            QVERIFY(bMissingPid.draftFromUpstream("corpus:r8-pack-1", "override").isEmpty());
            qunsetenv("R8CLI_UPSTREAM_DB");

            // Case B: Initially healthy pack -> externally delete meta.pack_id in-place -> saveLocalEntryForPack catches it live!
            Backend bLive(env.path() + "/f55_b_reg.db", nullptr, false);
            QVERIFY(bLive.addPack("r8-pack", "R8 Pack", "", upR8, env.path() + "/f55_lb/local.db", cliR8, "", "", "", packRoot));
            bLive.selectPack("r8-pack");
            QVERIFY(bLive.upstreamHealthy());
            {
                const QString cname = "mutate_up_inplace";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(upR8);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DELETE FROM meta WHERE key = 'pack_id'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QCOMPARE(bLive.saveLocalEntry("ov-mut", "override", "Mutated", "S", "Body", "override", "r8-pack-1", "r8-pack-1", "override", true, false), QString());
            QVERIFY(!bLive.upstreamHealthy());
            QVERIFY(bLive.lastError().contains("pack_id"));
            // Independent local editing still works!
            QVERIFY(!bLive.saveLocalEntry("dev-indep", "device", "Independent", "S", "Local body", "device", "", "", "", true, false).isEmpty());
        }

        // UI F56: Renaming registry.db-wal behind live Backend is caught by m_regSidecarDevInos revalidation.
        {
            const QString regPath = env.path() + "/f56_reg.db";
            const QString up1 = env.path() + "/f56_up1.db";
            const QString up2 = env.path() + "/f56_up2.db";
            createSyntheticUpstreamDb(up1, "f56-a", "A", "a1", "A1");
            createSyntheticUpstreamDb(up2, "f56-b", "B", "b1", "B1");
            Backend b(regPath, nullptr, false);
            QVERIFY(b.addPack("f56-a", "A", "", up1, env.path() + "/f56_la/local.db", "", "", ""));
            QVERIFY(QFileInfo::exists(regPath + "-wal"));
            QVERIFY(QFile::rename(regPath + "-wal", regPath + "-wal.moved"));
            QVERIFY(!b.addPack("f56-b", "B", "", up2, env.path() + "/f56_lb/local.db", "", "", ""));
            QVERIFY(b.lastError().contains("moved or renamed"));
            QVERIFY(!b.removePack("f56-a"));
            QVERIFY(b.lastError().contains("moved or renamed"));
        }

        // UI F57: local.jsonl family alias and sidecar alias rejected by addPack.
        {
            const QString regPath = env.path() + "/f57_reg.db";
            const QString locDir = env.path() + "/f57_loc";
            QVERIFY(QDir().mkpath(locDir));
            const QString jsonlUp = locDir + "/local.jsonl";
            createSyntheticUpstreamDb(jsonlUp, "f57-a", "A", "a1", "A1");
            const QString okUp = env.path() + "/f57_ok_up.db";
            createSyntheticUpstreamDb(okUp, "f57-b", "B", "b1", "B1");
            Backend b(regPath, nullptr, false);
            QVERIFY(!b.addPack("f57-a", "A", "", jsonlUp, locDir + "/local.db", "", "", ""));
            QVERIFY(b.lastError().contains("aliased"));
            QVERIFY(b.addPack("f57-b", "B", "", okUp, locDir + "/local.db", "", "", ""));
            QVERIFY(!b.addPack("f57-wal", "Wal", "", okUp + "-wal", env.path() + "/f57_l2/local.db", "", "", ""));
            QVERIFY(b.lastError().contains("cross-pack"));
        }

        // UI F59 + Core F5 + Core F39 + Core F47 + UI F60:
        // All-row FTS5/vocab validation (row 2 unindexed, \uE000, \U0001F9EAtest, BLOB) + interactive Unicode search.
        {
            // 1. Row 1 indexed, Row 2 unindexed in problems -> REJECTED!
            const QString row2Bad = env.path() + "/r8_row2_prob.db";
            createSyntheticUpstreamDb(row2Bad, "r2p", "R2P", "s1", "First indexed");
            {
                const QString cname = "seed_r2p";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(row2Bad);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT INTO problems VALUES (2, 's2', 'Second', 'boot-kernel', 'Sym2', '', '', '', 'low', 'rare', '', 'ok', 'high', '', '', '')"));
                    QVERIFY(q.exec("INSERT INTO problem_sources VALUES (2, 'https://example.invalid/source/2')"));
                    QVERIFY(q.exec("INSERT INTO problems_fts VALUES ('Sym2', 'Second', '', '', '', 2)"));
                    // Drop the FTS5 postings for rowid 2 by keeping rowid 1 only or clearing & inserting empty FTS text?
                    // Clear all and reinsert row 1 cleanly + row 2 with mismatched FTS? Wait: test BOTH unindexed empty FTS (caught by EXCEPT)
                    // AND tampered FTS postings: delete row 2 and re-use 'rebuild' trick? Simpler: test row 1 indexed + row 2 with empty FTS or tampered FTS content.
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            // Also make an unindexed row 2 via triggerless mismatched FTS text ('Sym2' -> '')
            const QString row2Unindexed = env.path() + "/r8_row2_unidx.db";
            QVERIFY(QFile::copy(row2Bad, row2Unindexed));
            {
                const QString cname = "seed_r2u";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(row2Unindexed);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DELETE FROM problems_fts WHERE problem_id = 2"));
                    QVERIFY(q.exec("INSERT INTO problems_fts VALUES ('', '', '', '', '', 2)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            // 2. \uE000 unindexed vs \uE000abc + \U0001F9EAtest + Café + cafe\u0301teria + a\u0301b + 猫 indexed!
            const QString puaBad = env.path() + "/r8_pua_bad.db";
            createSyntheticUpstreamDb(puaBad, "puab", "PUAB", "p1", QString::fromUtf8("\uE000"));
            {
                const QString cname = "seed_puab";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(puaBad);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE problems SET symptom = '---', cause = '', fix = '---'"));
                    QVERIFY(q.exec("DELETE FROM problems_fts"));
                    QVERIFY(q.exec("INSERT INTO problems_fts VALUES ('---', '', '', '---', 'boot kernel', 1)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            // 3. BLOB value in skill_sections.heading -> REJECTED!
            const QString blobBad = env.path() + "/r8_blob_bad.db";
            createSyntheticUpstreamDb(blobBad, "blobb", "BlobB", "b1", "Valid");
            {
                const QString cname = "seed_blobb";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(blobBad);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE skill_sections SET heading = X'DEADBEEF'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            // 4. Fully indexed Unicode corpus + interactive search (UI F60)!
            const QString uniUp = env.path() + "/r8_uni_search.db";
            const QString symText = QString::fromUtf8("Café cafe\u0301teria a\u0301b 猫 \uE000abc \U0001F9EAtest");
            createSyntheticUpstreamDb(uniUp, "r8uni", "R8Uni", "uni-1", symText);
            {
                const QString cname = "seed_r8uni";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(uniUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare("UPDATE problems SET symptom = ?, cause = '', fix = 'Fix'");
                    q.addBindValue(symText);
                    QVERIFY(q.exec());
                    QVERIFY(q.exec("DELETE FROM problems_fts"));
                    q.prepare("INSERT INTO problems_fts VALUES (?, ?, '', 'Fix', 'boot kernel', 1)");
                    q.addBindValue(symText);
                    q.addBindValue(symText);
                    QVERIFY(q.exec());
                    // UI G16: add a second unrelated record so Unicode queries prove exact filtering, not unfiltered results.
                    QVERIFY(q.exec("INSERT INTO problems VALUES (2, 'unrelated-slug', 'Unrelated Record', 'boot', 'unrelated symptom', '', 'do nothing', '', 'low', 'rare', '', 'ok', 'high', '', '', '')"));
                    QVERIFY(q.exec("INSERT INTO problem_sources VALUES (2, 'https://example.invalid/source/2')"));
                    QVERIFY(q.exec("INSERT INTO problems_fts VALUES ('unrelated symptom', 'Unrelated Record', '', 'do nothing', '', 2)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            Backend b(env.path() + "/f59_reg.db", nullptr, false);
            QVERIFY(b.addPack("r2p", "R2P", "", row2Unindexed, env.path() + "/l_r2u/local.db", "", "", ""));
            b.selectPack("r2p");
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());

            QVERIFY(b.addPack("puab", "PUAB", "", puaBad, env.path() + "/l_puab/local.db", "", "", ""));
            b.selectPack("puab");
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());

            QVERIFY(b.addPack("blobb", "BlobB", "", blobBad, env.path() + "/l_blobb/local.db", "", "", ""));
            b.selectPack("blobb");
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());

            QVERIFY(b.addPack("r8uni", "R8Uni", "", uniUp, env.path() + "/l_r8uni/local.db", "", "", ""));
            b.selectPack("r8uni");
            b.setUpstreamSection("corpus");
            QVERIFY(b.upstreamHealthy());
            QVERIFY(b.packStatus().value("upstreamSchemaOk").toBool());

            // Seed one Unicode local entry and one unrelated local entry.
            QVERIFY(!b.saveLocalEntry("u-loc", "env", symText, "S", symText, "env", "", "", "", true, false).isEmpty());
            QVERIFY(!b.saveLocalEntry("u-loc-other", "env", "Unrelated Local", "S", "completely unrelated text", "env", "", "", "", true, false).isEmpty());
            QCOMPARE(b.upstreamItems().size(), 2);
            QCOMPARE(b.localItems().size(), 2);

            const QStringList uniQueries = {
                QString::fromUtf8("猫"),
                QString::fromUtf8("Café"),
                QString::fromUtf8("cafe\u0301teria"),
                QString::fromUtf8("a\u0301b"),
                QString::fromUtf8("\uE000abc"),
                QString::fromUtf8("\U0001F9EAtest"),
            };
            for (const QString &uq : uniQueries) {
                b.setUpstreamSearch(uq);
                QCOMPARE(b.upstreamItems().size(), 1);
                QCOMPARE(b.upstreamItems().first().toMap().value("slug").toString(), QStringLiteral("uni-1"));
                b.setLocalSearch(uq);
                QCOMPARE(b.localItems().size(), 1);
                QCOMPARE(b.localItems().first().toMap().value("id").toString(), QStringLiteral("u-loc"));
            }
            b.setUpstreamSearch(QStringLiteral("zzz_nonexistent_token_zzz"));
            QCOMPARE(b.upstreamItems().size(), 0);
            b.setLocalSearch(QStringLiteral("zzz_nonexistent_token_zzz"));
            QCOMPARE(b.localItems().size(), 0);
        }
    }

    void round9ConvergenceAndParity() {
        IsolatedEnvGuard env;

        // 1. Core F62: Stale FTS5 shadow postings rejected by PRAGMA quick_check(1).
        {
            const QString staleUp = env.path() + "/r9_stale_fts.db";
            createSyntheticUpstreamDb(staleUp, "r9stl", "R9 Stale", "s1", "First");
            {
                const QString cname = "seed_r9_stale";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(staleUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT INTO problems VALUES (2, 's2', 'Second', 'boot-kernel', 'beta', '', 'Fix2', '', 'low', 'rare', '', 'ok', 'high', '', '', '')"));
                    QVERIFY(q.exec("INSERT INTO problem_sources VALUES (2, 'https://example.invalid/source/2')"));
                    QVERIFY(q.exec("INSERT INTO problems_fts VALUES ('beta', 'Second', '', 'Fix2', '', 2)"));
                    QVERIFY(q.exec("UPDATE problems SET symptom = 'raretoken' WHERE id = 2"));
                    QVERIFY(q.exec("UPDATE problems_fts_content SET c0 = 'raretoken' WHERE id = 2"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend b(env.path() + "/r9_f62c_reg.db", nullptr, false);
            QVERIFY(b.addPack("r9stl", "R9 Stale", "", staleUp, env.path() + "/l_r9stl/local.db", "", "", ""));
            b.selectPack("r9stl");
            QVERIFY(!b.upstreamHealthy());
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());
        }

        // 2. UI F66: Matching BLOB section_id in skill_sections and skill_sections_fts rejected.
        {
            const QString blobSidUp = env.path() + "/r9_blob_sid.db";
            createSyntheticUpstreamDb(blobSidUp, "r9bsid", "R9 BlobSid", "bs1", "Valid");
            {
                const QString cname = "seed_r9_bsid";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(blobSidUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DELETE FROM skill_sections_fts"));
                    QVERIFY(q.exec("DELETE FROM skill_sections"));
                    QVERIFY(q.exec("INSERT INTO skill_sections VALUES (1, X'CAFE', 'omarchy', 'SKILL.md', 'Heading', 1, 1, 'Body')"));
                    QVERIFY(q.exec("INSERT INTO skill_sections_fts VALUES ('Heading', 'omarchy', 'SKILL.md', 'Body', X'CAFE')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend b(env.path() + "/r9_f66_reg.db", nullptr, false);
            QVERIFY(b.addPack("r9bsid", "R9 BlobSid", "", blobSidUp, env.path() + "/l_r9bsid/local.db", "", "", ""));
            b.selectPack("r9bsid");
            QVERIFY(!b.upstreamHealthy());
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());
        }

        // 3. UI F62 + F63 + F64: Derived pack_id from product, '..' symlink traversal, and FIFO O_NONBLOCK.
        {
            const QString packRoot = env.path() + "/packs/r9-derived";
            const QString skillDir = packRoot + "/python";
            QVERIFY(QDir().mkpath(skillDir + "/data"));
            QVERIFY(QDir().mkpath(skillDir + "/scripts"));
            const QString realCfgDir = env.path() + "/r9_real_cfg";
            QVERIFY(QDir().mkpath(realCfgDir));
            const QString realPackJson = realCfgDir + "/pack.json";
            QVERIFY(write(realPackJson, "{\"product\":\"Python\",\"skill_name\":\"python\",\"cli_name\":\"pypack\"}\n"));
            QVERIFY(write(packRoot + "/install.sh", "#!/bin/sh\nexit 0\n"));
            QFile::setPermissions(packRoot + "/install.sh", QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);
            const QString cli = skillDir + "/scripts/pypack";
            QVERIFY(write(cli, "#!/bin/sh\necho OK\n"));
            QFile::setPermissions(cli, QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);

            const QString up = skillDir + "/data/upstream.db";
            createSyntheticUpstreamDb(up, "python", "Python", "py-1", "Py 1");
            {
                const QString cname = "seed_r9_drv_meta";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(up);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('skill_name', 'python')"));
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('cli_name', 'pypack')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QVERIFY(write(packRoot + "/.skillpack-manifest.json",
                          QStringLiteral("{\"schema_version\":1,\"build_config\":{\"pack\":null,\"pack_path\":\"%1\"}}\n")
                              .arg(realPackJson).toUtf8()));

            Backend bOk(env.path() + "/r9_f62_ok.db", nullptr, false);
            QVERIFY(bOk.addPack("python", "Python", "", up, env.path() + "/l_f62_ok/local.db", cli, "", "", "", packRoot));
            bOk.selectPack("python");
            QVERIFY(bOk.upstreamHealthy());

            // Removing meta.pack_id fails both WITH cli and WITHOUT cli because derived pack_id ("python") is enforced!
            const QString strippedUp = env.path() + "/r9_drv_stripped.db";
            QVERIFY(QFile::copy(up, strippedUp));
            {
                const QString cname = "seed_r9_strip_drv";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(strippedUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DELETE FROM meta WHERE key = 'pack_id'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            qputenv("PYPACK_UPSTREAM_DB", strippedUp.toUtf8());
            auto clearPyEnv = qScopeGuard([] { qunsetenv("PYPACK_UPSTREAM_DB"); });

            const QString bad1Reg = env.path() + "/r9_f62_bad1.db";
            {
                Backend bSeedCli(bad1Reg, nullptr, false);
                QVERIFY(!bSeedCli.addPack("python", "Python", "", strippedUp, env.path() + "/l_f62_b1/local.db", cli, "", "", "", packRoot));
                QVERIFY(bSeedCli.addPack("python", "Python", "", up, env.path() + "/l_f62_b1/local.db", cli, "", "", "", packRoot));
            }
            QVERIFY(setPackColumnForTest(bad1Reg, "python", "upstream_db", strippedUp));
            Backend bNoPidCli(bad1Reg, nullptr, false);
            bNoPidCli.selectPack("python");
            QVERIFY(!bNoPidCli.upstreamHealthy());
            QCOMPARE(bNoPidCli.packStatus().value("health").toString(), QStringLiteral("degraded"));

            Backend bNoPidNoCli(env.path() + "/r9_f62_bad2.db", nullptr, false);
            QVERIFY(bNoPidNoCli.addPack("python", "Python", "", strippedUp, env.path() + "/l_f62_b2/local.db", "", "", "", "", packRoot));
            bNoPidNoCli.selectPack("python");
            QVERIFY(!bNoPidNoCli.upstreamHealthy());
            QCOMPARE(bNoPidNoCli.packStatus().value("health").toString(), QStringLiteral("degraded"));

            // F63: '..' symlink jump in pack_path is rejected when upstream.db is absent.
            const QString symJump = env.path() + "/r9_sym_jump";
            QVERIFY(QFile::link(realCfgDir, symJump));
            const QString dotdotPath = symJump + "/../r9_real_cfg/pack.json";
            QVERIFY(write(packRoot + "/.skillpack-manifest.json", "{\"schema_version\":1,\"pack_id\":\"python\",\"skill_name\":\"python\",\"cli_name\":\"pypack\"}\n"));
            const QString f63Reg = env.path() + "/r9_f63_reg.db";
            const QString f63Loc = env.path() + "/l_f63/local.db";
            {
                Backend bSeed(f63Reg, nullptr, false);
                QVERIFY(bSeed.addPack("python", "Python", "", up, f63Loc, cli, "", "", "", packRoot));
            }
            QVERIFY(setPackColumnForTest(f63Reg, "python", "upstream_db", env.path() + "/absent_f63.db"));
            QVERIFY(write(packRoot + "/.skillpack-manifest.json",
                          QStringLiteral("{\"schema_version\":1,\"build_config\":{\"pack\":null,\"pack_path\":\"%1\"}}\n")
                              .arg(dotdotPath).toUtf8()));
            Backend bDotDot(f63Reg, nullptr, false);
            bDotDot.selectPack("python");
            bDotDot.runDiscoverSave();
            QVERIFY(!bDotDot.busy());
            QVERIFY(bDotDot.lastError().contains("Unreadable or unsafe build_config.pack_path"));

            // F64: FIFO at pack_path fails immediately without blocking (O_NONBLOCK).
            const QString fifoPath = realCfgDir + "/pack_fifo.json";
            QCOMPARE(::mkfifo(fifoPath.toLocal8Bit().constData(), 0600), 0);
            QVERIFY(write(packRoot + "/.skillpack-manifest.json",
                          QStringLiteral("{\"schema_version\":1,\"build_config\":{\"pack\":null,\"pack_path\":\"%1\"}}\n")
                              .arg(fifoPath).toUtf8()));
            QElapsedTimer timer;
            timer.start();
            bDotDot.runDiscoverSave();
            QVERIFY(timer.elapsed() < 2000);
            QVERIFY(!bDotDot.busy());
            QVERIFY(bDotDot.lastError().contains("Unreadable or unsafe build_config.pack_path"));
        }

        // 4. UI F65: Resolved canonical DB family catches symlinked upstream vs target -wal/-shm/-journal.
        {
            const QString realUp = env.path() + "/r9_real_target_up.db";
            createSyntheticUpstreamDb(realUp, "f65a", "F65A", "s1", "S1");
            const QString symUp = env.path() + "/r9_sym_up.db";
            QVERIFY(QFile::link(realUp, symUp));

            Backend b(env.path() + "/r9_f65_reg.db", nullptr, false);
            QVERIFY(b.addPack("f65a", "F65A", "", symUp, env.path() + "/l_f65a/local.db", "", "", ""));
            for (const QString &sfx : {QStringLiteral("-wal"), QStringLiteral("-shm"), QStringLiteral("-journal")}) {
                const QString scUp = realUp + sfx;
                createSyntheticUpstreamDb(scUp, "f65b", "F65B", "s2", "S2");
                QVERIFY(!b.addPack("f65b", "F65B", "", scUp, env.path() + "/l_f65b/local.db", "", "", ""));
                QVERIFY(b.lastError().contains("alias"));
            }
        }

        // 5. UI F67: Deleting source record in-place blocks new derived clone save while preserving local edits.
        {
            const QString up = env.path() + "/r9_f67_up.db";
            createSyntheticUpstreamDb(up, "f67", "F67", "slug-live", "Live Slug");
            {
                const QString cname = "seed_r9_f67_extra";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(up);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT INTO problems VALUES (2, 'slug-keep', 'Keep', 'boot-kernel', 'SymK', '', 'FixK', '', 'low', 'rare', '', 'ok', 'high', '', '', '')"));
                    QVERIFY(q.exec("INSERT INTO problem_sources VALUES (2, 'https://example.invalid/source/2')"));
                    QVERIFY(q.exec("INSERT INTO problems_fts VALUES ('SymK', 'Keep', '', 'FixK', '', 2)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend b(env.path() + "/r9_f67_reg.db", nullptr, false);
            QVERIFY(b.addPack("f67", "F67", "", up, env.path() + "/l_f67/local.db", "", "", ""));
            b.selectPack("f67");
            QVERIFY(b.upstreamHealthy());
            QVERIFY(b.openUpstreamBySlug("slug-live"));
            const QVariantMap draft = b.draftFromUpstream("corpus:slug-live", "clone");
            QCOMPARE(draft.value("sourceSlug").toString(), QStringLiteral("slug-live"));

            // Delete slug-live from upstream.db while keeping upstream.db valid and healthy via slug-keep.
            {
                const QString cname = "del_r9_f67";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(up);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DELETE FROM problem_sources WHERE problem_id = 1"));
                    QVERIFY(q.exec("DELETE FROM problem_sources WHERE problem_id = 1"));
                QVERIFY(q.exec("DELETE FROM problem_tags WHERE problem_id = 1"));
                    QVERIFY(q.exec("DELETE FROM problems_fts WHERE problem_id = 1"));
                    QVERIFY(q.exec("DELETE FROM problems WHERE id = 1"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QCOMPARE(b.saveLocalEntry(draft.value("id").toString(), "device", draft.value("title").toString(),
                                      draft.value("summary").toString(), draft.value("body").toString(),
                                      draft.value("tags").toString(), "", "slug-live", "clone", true, false),
                     QString());
            QVERIFY(b.lastError().contains("no longer exists"));

            // Independent local editing stays available!
            QVERIFY(!b.saveLocalEntry("local-only-f67", "device", "Independent", "S", "Local body", "device", "", "", "", true, false).isEmpty());
        }

        // 6. UI F68: Sidecar identity remains tracked across multiple mutations and rejects rename/move.
        {
            const QString regPath = env.path() + "/r9_f68_reg.db";
            const QString up1 = env.path() + "/r9_f68_1.db";
            const QString up2 = env.path() + "/r9_f68_2.db";
            const QString up3 = env.path() + "/r9_f68_3.db";
            createSyntheticUpstreamDb(up1, "f68a", "F68A", "s1", "S1");
            createSyntheticUpstreamDb(up2, "f68b", "F68B", "s2", "S2");
            createSyntheticUpstreamDb(up3, "f68c", "F68C", "s3", "S3");
            Backend b(regPath, nullptr, false);
            QVERIFY(b.addPack("f68a", "F68A", "", up1, env.path() + "/l_f68a/local.db", "", "", ""));
            QVERIFY(b.addPack("f68b", "F68B", "", up2, env.path() + "/l_f68b/local.db", "", "", ""));
            const QString walPath = regPath + "-wal";
            QVERIFY(QFileInfo::exists(walPath));
            QVERIFY(QFile::rename(walPath, walPath + ".moved"));
            QVERIFY(!b.addPack("f68c", "F68C", "", up3, env.path() + "/l_f68c/local.db", "", "", ""));
            QVERIFY(b.lastError().contains("moved") || b.lastError().contains("deleted") || b.lastError().contains("sidecar"));
        }
    }

    void round10ConvergenceAndParity() {
        IsolatedEnvGuard env;

        // 1. UI F69: Unreadable and malformed JSON pack_path degrade both with and without CLI; generic DB stays healthy.
        {
            const QString packRoot = env.path() + "/packs/r10-f69";
            const QString skillDir = packRoot + "/py";
            QVERIFY(QDir().mkpath(skillDir + "/data"));
            QVERIFY(QDir().mkpath(skillDir + "/scripts"));
            QVERIFY(write(packRoot + "/install.sh", "#!/bin/sh\nexit 0\n"));
            QFile::setPermissions(packRoot + "/install.sh", QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);
            const QString cli = skillDir + "/scripts/pypack";
            QVERIFY(write(cli, "#!/bin/sh\necho OK\n"));
            QFile::setPermissions(cli, QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);

            const QString up = skillDir + "/data/upstream.db";
            createSyntheticUpstreamDb(up, "pypack", "PyPack", "py-1", "Py 1");
            {
                const QString cname = "seed_r10_f69";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(up);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('skill_name', 'py'), ('cli_name', 'pypack')"));
                    QVERIFY(q.exec("DELETE FROM meta WHERE key = 'pack_id'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            QVERIFY(QDir().mkpath(env.home() + "/.local/bin"));
            QVERIFY(QFile::link(cli, env.home() + "/.local/bin/pypack"));

            const QString readableCfg = env.path() + "/f69_readable.json";
            QVERIFY(write(readableCfg, "{\"pack_id\":\"pypack\",\"skill_name\":\"py\",\"cli_name\":\"pypack\"}\n"));
            QVERIFY(write(packRoot + "/.skillpack-manifest.json",
                          QStringLiteral("{\"schema_version\":1,\"build_config\":{\"pack\":null,\"pack_path\":\"%1\"}}\n")
                              .arg(readableCfg).toUtf8()));

            // UI F81: Use separate registries so cross-pack alias filtering never masks the manifest check.
            const QString regCli = env.path() + "/f69_reg_cli.db";
            const QString regNoCli = env.path() + "/f69_reg_nocli.db";
            auto seedSingleReg = [&](const QString &regPath, const QString &cliVal, const QString &locSub) {
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "seed_" + locSub);
                    db.setDatabaseName(regPath);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE packs (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                                   "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                                   "pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '', "
                                   "upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"));
                    q.prepare("INSERT INTO packs VALUES ('pypack', 'PyPack', '', ?, ?, ?, ?, '', '', '', '2026-12-16T00:00:00Z')");
                    q.addBindValue(up);
                    q.addBindValue(env.path() + "/" + locSub + "/local.db");
                    q.addBindValue(cliVal);
                    q.addBindValue(packRoot);
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase("seed_" + locSub);
            };
            seedSingleReg(regCli, cli, "l_f69_1");
            seedSingleReg(regNoCli, "", "l_f69_2");

            const QString unreadableCfg = env.path() + "/f69_unreadable.json";
            QVERIFY(write(unreadableCfg, "{\"pack_id\":\"pypack\",\"skill_name\":\"py\",\"cli_name\":\"pypack\"}\n"));
            QFile::setPermissions(unreadableCfg, QFile::Permissions{});  // 0000
            auto restorePerm = qScopeGuard([&] {
                QFile::setPermissions(unreadableCfg, QFile::ReadOwner | QFile::WriteOwner);
            });
            QVERIFY(write(packRoot + "/.skillpack-manifest.json",
                          QStringLiteral("{\"schema_version\":1,\"build_config\":{\"pack\":null,\"pack_path\":\"%1\"}}\n")
                              .arg(unreadableCfg).toUtf8()));

            Backend bCli(regCli, nullptr, false);
            QCOMPARE(bCli.activePackId(), QString("pypack"));
            QVERIFY(!bCli.upstreamHealthy());
            QCOMPARE(bCli.packStatus().value("health").toString(), QString("degraded"));
            bCli.runDiscoverSave();
            QVERIFY(!bCli.busy());
            QVERIFY(bCli.lastError().contains("Unreadable or unsafe build_config.pack_path"));

            Backend bNoCli(regNoCli, nullptr, false);
            QCOMPARE(bNoCli.activePackId(), QString("pypack"));
            QVERIFY(!bNoCli.upstreamHealthy());
            QCOMPARE(bNoCli.packStatus().value("health").toString(), QString("degraded"));

            // Malformed JSON in pack_path also degrades cleanly in both registries.
            const QString badJsonCfg = env.path() + "/f69_bad.json";
            QVERIFY(write(badJsonCfg, "{not valid json"));
            QVERIFY(write(packRoot + "/.skillpack-manifest.json",
                          QStringLiteral("{\"schema_version\":1,\"build_config\":{\"pack\":null,\"pack_path\":\"%1\"}}\n")
                              .arg(badJsonCfg).toUtf8()));
            bCli.refreshAll();
            QCOMPARE(bCli.activePackId(), QString("pypack"));
            QVERIFY(!bCli.upstreamHealthy());
            QCOMPARE(bCli.packStatus().value("health").toString(), QString("degraded"));
            bCli.runDiscoverSave();
            QVERIFY(!bCli.busy());
            QVERIFY(bCli.lastError().contains("Malformed JSON in build_config.pack_path"));

            bNoCli.refreshAll();
            QCOMPARE(bNoCli.activePackId(), QString("pypack"));
            QVERIFY(!bNoCli.upstreamHealthy());
            QCOMPARE(bNoCli.packStatus().value("health").toString(), QString("degraded"));

            // Generic DB without pack_root / .skillpack-manifest.json remains healthy.
            const QString genUp = env.path() + "/f69_generic.db";
            createSyntheticUpstreamDb(genUp, "gen", "Generic", "g-1", "Gen 1");
            Backend bGen(env.path() + "/f69_reg_gen.db", nullptr, false);
            QVERIFY(bGen.addPack("gen", "Generic", "", genUp, env.path() + "/l_f69_gen/local.db", "", "", ""));
            QCOMPARE(bGen.activePackId(), QString("gen"));
            QVERIFY(bGen.upstreamHealthy());
            QCOMPARE(bGen.packStatus().value("health").toString(), QString("healthy"));
        }

        // 2. UI F70 + F81: Healthy baseline at exact CLI path, then space-padded pack_id/skill_name/cli_name rejected verbatim.
        {
            const QString packRoot = env.path() + "/packs/r10-f70";
            const QString skillDir = packRoot + "/py";
            QVERIFY(QDir().mkpath(skillDir + "/data"));
            QVERIFY(QDir().mkpath(skillDir + "/scripts"));
            QVERIFY(write(packRoot + "/install.sh", "#!/bin/sh\nexit 0\n"));
            QFile::setPermissions(packRoot + "/install.sh", QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);
            QVERIFY(write(packRoot + "/.skillpack-manifest.json",
                          "{\"schema_version\":1,\"build_config\":{\"pack\":{\"pack_id\":\"pypack\",\"skill_name\":\"py\",\"cli_name\":\"pypack\"}}}\n"));
            const QString cli = skillDir + "/scripts/pypack";
            QVERIFY(write(cli, "#!/bin/sh\necho OK\n"));
            QFile::setPermissions(cli, QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);
            const QString binLink = env.home() + "/.local/bin/pypack";
            QFile::remove(binLink);
            QVERIFY(QFile::link(cli, binLink));

            const QString exactUp = skillDir + "/data/upstream.db";
            createSyntheticUpstreamDb(exactUp, "pypack", "PyPack", "p-1", "P 1");
            auto setExactMeta = [&]() {
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "seed_f70_exact");
                    db.setDatabaseName(exactUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('pack_id', 'pypack'), ('skill_name', 'py'), ('cli_name', 'pypack')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase("seed_f70_exact");
            };
            setExactMeta();

            const QString reg = env.path() + "/f70_reg.db";
            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("pypack", "PyPack", "", exactUp, env.path() + "/l_f70/local.db", cli, "", "", "", packRoot));
            QCOMPARE(b.activePackId(), QString("pypack"));
            QVERIFY(b.upstreamHealthy());
            QCOMPARE(b.packStatus().value("health").toString(), QString("healthy"));

            for (const QString &field : {QStringLiteral("pack_id"), QStringLiteral("skill_name"), QStringLiteral("cli_name")}) {
                setExactMeta();
                b.refreshAll();
                QVERIFY(b.upstreamHealthy());
                QCOMPARE(b.packStatus().value("health").toString(), QString("healthy"));
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "pad_f70_" + field);
                    db.setDatabaseName(exactUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare("INSERT OR REPLACE INTO meta VALUES (?, ?)");
                    q.addBindValue(field);
                    q.addBindValue(field == "pack_id" ? QString(" pypack ")
                                                      : (field == "skill_name" ? QString(" py ") : QString(" pypack ")));
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase("pad_f70_" + field);
                b.refreshAll();
                QCOMPARE(b.activePackId(), QString("pypack"));
                QVERIFY(!b.upstreamHealthy());
                QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
                b.runDiscoverSave();
                QVERIFY(!b.busy());
                const QString expectedToken = (field == QLatin1String("skill_name"))
                    ? QStringLiteral("pack skill")
                    : field;
                QVERIFY2(b.lastError().contains(expectedToken), qPrintable(b.lastError()));
            }
        }

        // 3. UI F71: Explicit role-only DB family expansion (no filename sniffing).
        {
            const QString regDir = env.path() + "/f71_reg_dir";
            QVERIFY(QDir().mkpath(regDir));
            const QString regAsLocal = regDir + "/local.db";
            const QString upNamedLock = regDir + "/local.db.lock";
            createSyntheticUpstreamDb(upNamedLock, "f71a", "F71A", "s1", "S1");
            Backend bReg(regAsLocal, nullptr, false);
            QVERIFY(!bReg.addPack("f71a", "F71A", "", upNamedLock, env.path() + "/l_f71a/local.db", "", "", ""));
            QVERIFY(bReg.lastError().contains("alias"));

            const QString upDir = env.path() + "/f71_up_dir";
            QVERIFY(QDir().mkpath(upDir));
            const QString upLocal = upDir + "/local.db";
            const QString upJsonl = upDir + "/local.jsonl";
            const QString upReg = upDir + "/registry.db";
            const QString upRegLock = upDir + "/registry.db.lock";
            createSyntheticUpstreamDb(upLocal, "u1", "U1", "u1-1", "U1");
            createSyntheticUpstreamDb(upJsonl, "u2", "U2", "u2-1", "U2");
            createSyntheticUpstreamDb(upReg, "u3", "U3", "u3-1", "U3");
            createSyntheticUpstreamDb(upRegLock, "u4", "U4", "u4-1", "U4");
            Backend b(env.path() + "/f71_main_reg.db", nullptr, false);
            QVERIFY(b.addPack("u1", "U1", "", upLocal, env.path() + "/l_f71_1/local.db", "", "", ""));
            QVERIFY(b.addPack("u2", "U2", "", upJsonl, env.path() + "/l_f71_2/local.db", "", "", ""));
            QVERIFY(b.addPack("u3", "U3", "", upReg, env.path() + "/l_f71_3/local.db", "", "", ""));
            QVERIFY(b.addPack("u4", "U4", "", upRegLock, env.path() + "/l_f71_4/local.db", "", "", ""));
        }

        // 4. UI F72: Deleted problem sharing slug 'this-py-skill' with an active skill cannot be cloned.
        {
            const QString up = env.path() + "/r10_f72_up.db";
            createSyntheticUpstreamDb(up, "f72", "F72", "this-py-skill", "Colliding Problem");
            {
                const QString cname = "seed_f72";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(up);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT INTO problems VALUES (2, 'other-slug', 'Other', 'boot-kernel', 'SymO', '', 'FixO', '', 'low', 'rare', '', 'ok', 'high', '', '', '')"));
                    QVERIFY(q.exec("INSERT INTO problem_sources VALUES (2, 'https://example.invalid/source/2')"));
                    QVERIFY(q.exec("INSERT INTO problems_fts VALUES ('SymO', 'Other', '', 'FixO', '', 2)"));
                    QVERIFY(q.exec("INSERT INTO skills VALUES ('this-py-skill', 'Colliding Skill', '[\"SKILL.md\"]')"));
                    QVERIFY(q.exec("INSERT INTO skill_docs VALUES (2, 'this-py-skill', 'SKILL.md', 'Colliding Skill', '# Colliding')"));
                    QVERIFY(q.exec("INSERT INTO skill_sections VALUES (2, 'this-py-skill', 'this-py-skill', 'SKILL.md', 'Colliding', 1, 1, '# Colliding')"));
                    QVERIFY(q.exec("INSERT INTO skill_sections_fts VALUES ('Colliding', 'this-py-skill', 'SKILL.md', '# Colliding', 'this-py-skill')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend b(env.path() + "/f72_reg.db", nullptr, false);
            QVERIFY(b.addPack("f72", "F72", "", up, env.path() + "/l_f72/local.db", "", "", ""));
            b.selectPack("f72");
            QVERIFY(b.openUpstreamBySlug("this-py-skill"));
            const QVariantMap draft = b.draftFromUpstream("corpus:this-py-skill", "clone");
            QCOMPARE(draft.value("sourceSlug").toString(), QString("this-py-skill"));
            QCOMPARE(draft.value("sourceType").toString(), QString("problem"));

            // Delete the problem and its tags/FTS while leaving skill + section 'this-py-skill' intact!
            {
                const QString cname = "del_f72";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(up);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DELETE FROM problem_sources WHERE problem_id = 1"));
                    QVERIFY(q.exec("DELETE FROM problem_sources WHERE problem_id = 1"));
                QVERIFY(q.exec("DELETE FROM problem_tags WHERE problem_id = 1"));
                    QVERIFY(q.exec("DELETE FROM problems_fts WHERE problem_id = 1"));
                    QVERIFY(q.exec("DELETE FROM problems WHERE id = 1"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QCOMPARE(b.saveLocalEntry(draft.value("id").toString(), "device", draft.value("title").toString(),
                                      draft.value("summary").toString(), draft.value("body").toString(),
                                      draft.value("tags").toString(), "", draft.value("sourceSlug").toString(),
                                      "clone", true, false, draft.value("sourceType").toString()),
                     QString());
            QVERIFY(b.lastError().contains("no longer exists"));
            // Independent local save stays working!
            QVERIFY(!b.saveLocalEntry("f72-indep", "device", "Independent", "S", "Body", "device", "", "", "", true, false).isEmpty());
        }

        // 5. UI F73: Post-write snapshotProcSelfFds failure preserves tracked m_regSidecarDevInos and catches subsequent WAL rename.
        {
            const QString regPath = env.path() + "/r10_f73_reg.db";
            const QString up1 = env.path() + "/r10_f73_1.db";
            const QString up2 = env.path() + "/r10_f73_2.db";
            const QString up3 = env.path() + "/r10_f73_3.db";
            createSyntheticUpstreamDb(up1, "f73a", "F73A", "s1", "S1");
            createSyntheticUpstreamDb(up2, "f73b", "F73B", "s2", "S2");
            createSyntheticUpstreamDb(up3, "f73c", "F73C", "s3", "S3");
            Backend b(regPath, nullptr, false);
            QVERIFY(b.addPack("f73a", "F73A", "", up1, env.path() + "/l_f73a/local.db", "", "", ""));
            QVERIFY(b.m_regSidecarDevInos.contains(QStringLiteral("-wal")));
            const auto origWalIdentity = b.m_regSidecarDevInos.value(QStringLiteral("-wal"));

            // In addPack, calls 1 and 2 are inside revalidateRegistryConnLocked, and call 3 is post-write recordOpenSidecarDevInos.
            b.setFailProcFdCountdownForTest(3);
            QVERIFY(!b.addPack("f73b", "F73B", "", up2, env.path() + "/l_f73b/local.db", "", "", ""));
            b.setFailProcFdCountdownForTest(0);
            QVERIFY(b.lastError().contains("open file descriptors"));
            QVERIFY(b.m_regSidecarDevInos.contains(QStringLiteral("-wal")));
            QCOMPARE(b.m_regSidecarDevInos.value(QStringLiteral("-wal")), origWalIdentity);

            const QString walPath = regPath + "-wal";
            QVERIFY(QFileInfo::exists(walPath));
            QVERIFY(QFile::rename(walPath, walPath + ".moved"));
            QVERIFY(!b.addPack("f73c", "F73C", "", up3, env.path() + "/l_f73c/local.db", "", "", ""));
            QVERIFY(b.lastError().contains("moved") || b.lastError().contains("deleted") || b.lastError().contains("sidecar"));
        }

        // 6. UI F74 + Core F64: Empty orphan problem_tags row rejected in C++.
        {
            const QString orphanUp = env.path() + "/r10_f74_orphan.db";
            createSyntheticUpstreamDb(orphanUp, "f74", "F74", "s1", "S1");
            {
                const QString cname = "seed_f74";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(orphanUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT INTO problem_tags VALUES (999999, '')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend b(env.path() + "/f74_reg.db", nullptr, false);
            QVERIFY(b.addPack("f74", "F74", "", orphanUp, env.path() + "/l_f74/local.db", "", "", ""));
            b.selectPack("f74");
            QVERIFY(!b.upstreamHealthy());
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());
        }

        // 7. UI F75: BLOB value in meta rejected in C++.
        {
            const QString blobMetaUp = env.path() + "/r10_f75_blob_meta.db";
            createSyntheticUpstreamDb(blobMetaUp, "f75", "F75", "s1", "S1");
            {
                const QString cname = "seed_f75";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(blobMetaUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE meta SET value = CAST('pypack' AS BLOB) WHERE key = 'pack_id'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            const QString reg = env.path() + "/f75_reg.db";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "seed_f75_reg");
                db.setDatabaseName(reg);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("CREATE TABLE packs (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                               "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                               "pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '', "
                               "upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"));
                q.prepare("INSERT INTO packs VALUES ('f75', 'F75', '', ?, ?, '', '', '', '', '', '2026-12-16T00:00:00Z')");
                q.addBindValue(blobMetaUp);
                q.addBindValue(env.path() + "/l_f75/local.db");
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase("seed_f75_reg");
            Backend b(reg, nullptr, false);
            QVERIFY(!b.upstreamHealthy());
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());
        }
    }

    void round11ConvergenceAndParity() {
        IsolatedEnvGuard env;

        // 1. UI F76 + F77 + F78: Manifest structure, conflicting definitions, and verbatim config/path validation.
        {
            const QString packRoot = env.path() + "/packs/r11-mf";
            const QString skillDir = packRoot + "/py";
            QVERIFY(QDir().mkpath(skillDir + "/data"));
            QVERIFY(QDir().mkpath(skillDir + "/scripts"));
            QVERIFY(write(packRoot + "/install.sh", "#!/bin/sh\nexit 0\n"));
            QFile::setPermissions(packRoot + "/install.sh", QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);
            const QString cli = skillDir + "/scripts/pypack";
            QVERIFY(write(cli, "#!/bin/sh\necho OK\n"));
            QFile::setPermissions(cli, QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);
            QVERIFY(QDir().mkpath(env.home() + "/.local/bin"));
            QVERIFY(QFile::link(cli, env.home() + "/.local/bin/pypack"));

            const QString up = skillDir + "/data/upstream.db";
            createSyntheticUpstreamDb(up, "pypack", "PyPack", "p-1", "P 1");
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "seed_r11_up");
                db.setDatabaseName(up);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('pack_id', 'pypack'), ('skill_name', 'py'), ('cli_name', 'pypack')"));
                db.close();
            }
            QSqlDatabase::removeDatabase("seed_r11_up");

            const QString extCfg = env.path() + "/r11_pack.json";
            QVERIFY(write(extCfg, "{\"pack_id\":\"pypack\",\"skill_name\":\"py\",\"cli_name\":\"pypack\"}\n"));

            auto checkBadManifest = [&](const QByteArray &mfJson, const QString &expectedSubstr) {
                QVERIFY(write(packRoot + "/.skillpack-manifest.json", "{\"schema_version\":1,\"pack_id\":\"pypack\"}\n"));
                const QString r11Reg = env.path() + "/r11_mf_reg_" + QString::number(QRandomGenerator::global()->generate()) + ".db";
                const QString r11Loc = env.path() + "/l_r11_" + QString::number(QRandomGenerator::global()->generate()) + "/local.db";
                {
                    Backend bSeed(r11Reg, nullptr, false);
                    QVERIFY(bSeed.addPack("pypack", "PyPack", "", up, r11Loc, cli, "", "", "", packRoot));
                }
                QVERIFY(write(packRoot + "/.skillpack-manifest.json", mfJson));
                Backend b(r11Reg, nullptr, false);
                QVERIFY(!b.upstreamHealthy());
                QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
                b.runDiscoverSave();
                QVERIFY(!b.busy());
                QVERIFY2(b.lastError().contains(expectedSubstr), qPrintable(b.lastError()));
            };

            // F76: build_config: null, bad schema_version, bad routers.
            checkBadManifest("{\"schema_version\":1,\"build_config\":null}\n", "build_config");
            checkBadManifest("{\"schema_version\":2}\n", "schema_version");
            checkBadManifest("{\"schema_version\":true}\n", "schema_version");
            checkBadManifest("{\"schema_version\":1,\"routers\":\"bad\"}\n", "routers");

            // F77: Conflicting top-level vs inline pack, and inline pack alongside missing pack_path.
            checkBadManifest("{\"schema_version\":1,\"pack_id\":\"other\",\"build_config\":{\"pack\":{\"pack_id\":\"pypack\",\"skill_name\":\"py\",\"cli_name\":\"pypack\"}}}\n", "Conflicting");
            checkBadManifest(QStringLiteral("{\"schema_version\":1,\"build_config\":{\"pack\":{\"pack_id\":\"pypack\",\"skill_name\":\"py\",\"cli_name\":\"pypack\"},\"pack_path\":\"%1/missing.json\"}}\n").arg(env.path()).toUtf8(), "pack_path");

            // F78: Trailing-space pack_path and space-padded config fields.
            checkBadManifest(QStringLiteral("{\"schema_version\":1,\"build_config\":{\"pack\":null,\"pack_path\":\"%1 \"}}\n").arg(extCfg).toUtf8(), "pack_path");
            checkBadManifest("{\"schema_version\":1,\"build_config\":{\"pack\":{\"pack_id\":\" pypack \",\"skill_name\":\"py\",\"cli_name\":\"pypack\"}}}\n", "pack_id");
            checkBadManifest("{\"schema_version\":1,\"build_config\":{\"pack\":{\"pack_id\":\"pypack\",\"skill_name\":\" py\",\"cli_name\":\"pypack\"}}}\n", "skill_name");
            checkBadManifest("{\"schema_version\":1,\"build_config\":{\"pack\":{\"pack_id\":\"pypack\",\"skill_name\":\"py\",\"cli_name\":\"pypack \"}}}\n", "cli_name");

            // Valid matching pack_path + inline pack + matching top-level passes cleanly!
            QVERIFY(write(packRoot + "/.skillpack-manifest.json",
                          QStringLiteral("{\"schema_version\":1,\"pack_id\":\"pypack\",\"build_config\":{\"pack\":{\"pack_id\":\"pypack\",\"skill_name\":\"py\",\"cli_name\":\"pypack\"},\"pack_path\":\"%1\"}}\n")
                              .arg(extCfg).toUtf8()));
            Backend bGood(env.path() + "/r11_good_reg.db", nullptr, false);
            QVERIFY(bGood.addPack("pypack", "PyPack", "", up, env.path() + "/l_r11_good/local.db", cli, "", "", "", packRoot));
            QVERIFY(bGood.upstreamHealthy());
            QCOMPARE(bGood.packStatus().value("health").toString(), QString("healthy"));
        }

        // 2. UI F79 + F80: Whitespace-edited draft preserves sourceType in Main.qml; ambiguous manual relink rejected; literal corpus:foo slug works.
        {
            IsolatedEnvGuard qmlEnv;
            Translator translator(qmlEnv.path() + "/language");
            QCoreApplication::installTranslator(&translator);
            Theme theme(qmlEnv.path());
            const QString up = qmlEnv.path() + "/r11_f79_80_up.db";
            createSyntheticUpstreamDb(up, "r11", "R11", "this-py-skill", "Colliding Problem");
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "seed_r11_up79");
                db.setDatabaseName(up);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("INSERT INTO problems VALUES (2, 'corpus:foo', 'Literal Prefix', 'boot-kernel', 'SymL', '', 'FixL', '', 'low', 'rare', '', 'ok', 'high', '', '', '')"));
                QVERIFY(q.exec("INSERT INTO problem_sources VALUES (2, 'https://example.invalid/source/2')"));
                QVERIFY(q.exec("INSERT INTO problems_fts VALUES ('SymL', 'Literal Prefix', '', 'FixL', '', 2)"));
                QVERIFY(q.exec("INSERT INTO skills VALUES ('this-py-skill', 'Colliding Skill', '[\"SKILL.md\"]')"));
                QVERIFY(q.exec("INSERT INTO skill_docs VALUES (2, 'this-py-skill', 'SKILL.md', 'Colliding Skill', '# Colliding')"));
                QVERIFY(q.exec("INSERT INTO skill_sections VALUES (2, 'this-py-skill', 'this-py-skill', 'SKILL.md', 'Colliding', 1, 1, '# Colliding')"));
                QVERIFY(q.exec("INSERT INTO skill_sections_fts VALUES ('Colliding', 'this-py-skill', 'SKILL.md', '# Colliding', 'this-py-skill')"));
                db.close();
            }
            QSqlDatabase::removeDatabase("seed_r11_up79");

            Backend b(qmlEnv.path() + "/r11_79_reg.db", nullptr, false);
            QVERIFY(b.addPack("r11", "R11", "", up, qmlEnv.path() + "/l_r11_79/local.db", "", "", ""));
            b.selectPack("r11");

            // F80: Literal 'corpus:foo' problem slug matches 'corpus:foo' and NOT 'foo'.
            QVERIFY(b.openUpstreamBySlug("corpus:foo"));
            const QVariantMap litDraft = b.draftFromUpstream("corpus:corpus:foo", "clone");
            QCOMPARE(litDraft.value("sourceSlug").toString(), QString("corpus:foo"));
            QCOMPARE(litDraft.value("sourceType").toString(), QString("problem"));
            QVERIFY(!b.saveLocalEntry("lit-ok", "device", "Lit", "S", "Body", "device", "", "corpus:foo", "clone", true, false, "problem").isEmpty());
            // Delete literal 'corpus:foo' and insert 'foo'; typed problem save for 'corpus:foo' MUST fail!
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "swap_f80");
                db.setDatabaseName(up);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("DELETE FROM problem_sources WHERE problem_id = 2"));
                    QVERIFY(q.exec("DELETE FROM problem_tags WHERE problem_id = 2"));
                QVERIFY(q.exec("DELETE FROM problems_fts WHERE problem_id = 2"));
                QVERIFY(q.exec("DELETE FROM problems WHERE id = 2"));
                QVERIFY(q.exec("INSERT INTO problems VALUES (3, 'foo', 'Bare Foo', 'boot-kernel', 'SymF', '', 'FixF', '', 'low', 'rare', '', 'ok', 'high', '', '', '')"));
                    QVERIFY(q.exec("INSERT INTO problem_sources VALUES (3, 'https://example.invalid/source/3')"));
                QVERIFY(q.exec("INSERT INTO problems_fts VALUES ('SymF', 'Bare Foo', '', 'FixF', '', 3)"));
                db.close();
            }
            QSqlDatabase::removeDatabase("swap_f80");
            QCOMPARE(b.saveLocalEntry("lit-bad", "device", "LitBad", "S", "Body", "device", "", "corpus:foo", "clone", true, false, "problem"), QString());
            QVERIFY(b.lastError().contains("no longer exists"));

            // F79: Ambiguous untagged manual relink ('foo' vs 'this-py-skill' colliding across problem/skill/section) is rejected!
            QCOMPARE(b.saveLocalEntry("ambig-manual", "device", "Ambig", "S", "Body", "device", "", "this-py-skill", "clone", true, false, ""), QString());
            QVERIFY(b.lastError().contains("ambiguous"));

            // F79 QML: Loading a problem draft in Main.qml, deleting the problem in upstream, and appending space to source field preserves sourceType='problem' and blocks save!
            QQmlApplicationEngine engine;
            engine.rootContext()->setContextProperty("translator", &translator);
            engine.rootContext()->setContextProperty("theme", &theme);
            engine.rootContext()->setContextProperty("backend", &b);
            engine.rootContext()->setContextProperty("initialTab", QString("upstream"));
            engine.load(QUrl("qrc:/Main.qml"));
            QVERIFY(!engine.rootObjects().isEmpty());
            auto *win = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
            QVERIFY(win);
            QVERIFY(QTest::qWaitForWindowExposed(win));
            QVERIFY(b.openUpstreamBySlug("this-py-skill"));
            QMetaObject::invokeMethod(win, "startFromUpstream", Q_ARG(QVariant, QString("clone")));
            QCOMPARE(win->property("editSourceSlug").toString(), QString("this-py-skill"));
            QCOMPARE(win->property("editSourceType").toString(), QString("problem"));
            // Delete the problem (leaving skill & section 'this-py-skill' in upstream).
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "del_f79");
                db.setDatabaseName(up);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("DELETE FROM problem_sources WHERE problem_id = 1"));
                QVERIFY(q.exec("DELETE FROM problem_tags WHERE problem_id = 1"));
                QVERIFY(q.exec("DELETE FROM problems_fts WHERE problem_id = 1"));
                QVERIFY(q.exec("DELETE FROM problems WHERE id = 1"));
                db.close();
            }
            QSqlDatabase::removeDatabase("del_f79");
            // Simulate user appending a space in the sourceSlug TextField via keyboard input: editSourceType stays 'problem'!
            QCoreApplication::processEvents();
            QQuickItem *slugField = item(win->contentItem(), "sourceSlugField");
            QVERIFY(slugField);
            slugField->forceActiveFocus();
            QCoreApplication::processEvents();
            QTest::keyClick(win, Qt::Key_End);
            QTest::keyClick(win, Qt::Key_Space);
            QCoreApplication::processEvents();
            QCOMPARE(win->property("editSourceSlug").toString(), QString("this-py-skill "));
            QCOMPARE(win->property("editSourceType").toString(), QString("problem"));
            QVERIFY(win->property("editDirty").toBool());
            QVariant savedRet;
            QMetaObject::invokeMethod(win, "saveCurrentLocal", Q_RETURN_ARG(QVariant, savedRet));
            QCOMPARE(savedRet.toString(), QString("false"));
            QVERIFY(b.lastError().contains("no longer exists"));
            // Changing the non-whitespace slug text via keyboard clears editSourceType to ''.
            QTest::keyClick(win, Qt::Key_X);
            QCoreApplication::processEvents();
            QCOMPARE(win->property("editSourceSlug").toString(), QString("this-py-skill x"));
            QCOMPARE(win->property("editSourceType").toString(), QString(""));
            QCoreApplication::removeTranslator(&translator);
        }

        // 3. Core F78: Stale local_fts content with matching rowid/entry_id is detected and rebuilt cleanly.
        {
            const QString up = env.path() + "/r11_f78_up.db";
            const QString loc = env.path() + "/r11_f78_loc/local.db";
            createSyntheticUpstreamDb(up, "f78", "F78", "s1", "S1");
            {
                Backend bInit(env.path() + "/r11_f78_reg.db", nullptr, false);
                QVERIFY(bInit.addPack("f78", "F78", "", up, loc, "", "", ""));
                bInit.selectPack("f78");
                QVERIFY(!bInit.saveLocalEntry("e1", "device", "GPU", "S", "CurrentBodyToken", "device", "", "", "", true, false).isEmpty());
            }
            // Corrupt local_fts body to stale text while keeping rowid and entry_id identical!
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "corrupt_local_fts");
                db.setDatabaseName(loc);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("SELECT rowid FROM local_entries WHERE id = 'e1'"));
                QVERIFY(q.next());
                const qint64 rid = q.value(0).toLongLong();
                QVERIFY(q.exec("DELETE FROM local_fts"));
                q.prepare("INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) "
                          "VALUES (?, 'GPU', 'S', '', 'device', 'ObsoleteStaleToken', 'e1')");
                q.addBindValue(rid);
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase("corrupt_local_fts");

            Backend bReopen(env.path() + "/r11_f78_reg.db", nullptr, false);
            bReopen.setLocalSearch("CurrentBodyToken");
            QCOMPARE(bReopen.localItems().size(), 1);
            bReopen.setLocalSearch("ObsoleteStaleToken");
            QCOMPARE(bReopen.localItems().size(), 0);
        }
    }

    void round12ConvergenceTests() {
        IsolatedEnvGuard env;

        // 1. UI F82: Manifest with empty/null build_config still requires valid meta pack_id, skill_name, cli_name.
        {
            const QString packRoot = env.path() + "/packs/f82-pack";
            QString up, cli;
            createPackRootWithCli(packRoot, "f82", "F82 Pack", "sk82", "cli82", "#!/bin/sh\nexit 0\n", &up, &cli);
            const QString upNoPid = env.path() + "/packs/f82-pack/sk82/data/upstream_nopid.db";
            QVERIFY(QFile::copy(up, upNoPid));
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "f82_del_pid");
                db.setDatabaseName(upNoPid);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("DELETE FROM meta WHERE key = 'pack_id'"));
                db.close();
            }
            QSqlDatabase::removeDatabase("f82_del_pid");
            const QString upOrig = env.path() + "/packs/f82-pack/sk82/data/upstream_orig.db";
            QVERIFY(QFile::copy(up, upOrig));
            const QByteArray validManifest = "{\"schema_version\":1,\"pack_id\":\"f82\",\"skill_name\":\"sk82\",\"cli_name\":\"cli82\"}\n";

            const QList<QByteArray> emptyManifests = {
                "{\"schema_version\":1,\"build_config\":{}}\n",
                "{\"schema_version\":1}\n",
                "{\"schema_version\":1,\"build_config\":{\"pack\":null,\"pack_path\":null}}\n",
            };
            for (int i = 0; i < emptyManifests.size(); ++i) {
                for (const QString &regCli : {cli, QString()}) {
                    const QString reg = env.path() + QStringLiteral("/r12_f82_%1_%2_reg.db").arg(i).arg(regCli.isEmpty() ? "nocli" : "cli");
                    const QString loc = env.path() + QStringLiteral("/r12_f82_%1_%2_loc/local.db").arg(i).arg(regCli.isEmpty() ? "nocli" : "cli");
                    if (!regCli.isEmpty()) {
                        QVERIFY(QFile::remove(up));
                        QVERIFY(QFile::copy(upOrig, up));
                        QVERIFY(write(packRoot + "/.skillpack-manifest.json", validManifest));
                        Backend bSeed(reg, nullptr, false);
                        QVERIFY(bSeed.addPack("f82", "F82 Pack", "", up, loc, regCli, "", "", "", packRoot));
                    }
                    QVERIFY(QFile::remove(up));
                    QVERIFY(QFile::copy(upNoPid, up));
                    QVERIFY(write(packRoot + "/.skillpack-manifest.json", emptyManifests[i]));
                    Backend b(reg, nullptr, false);
                    if (regCli.isEmpty())
                        QVERIFY(b.addPack("f82", "F82 Pack", "", up, loc, regCli, "", "", "", packRoot));
                    b.selectPack("f82");
                    QVERIFY(!b.upstreamHealthy());
                    QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
                }
            }
        }

        // 2. Core F78: Corrupted local_fts_content (SQLITE_CORRUPT_VTAB on DELETE) recovers via DROP + recreate + backfill.
        {
            const QString up = env.path() + "/r12_corrupt_up.db";
            const QString loc = env.path() + "/r12_corrupt_loc/local.db";
            createSyntheticUpstreamDb(up, "c78", "C78", "s1", "S1");
            {
                Backend bInit(env.path() + "/r12_corrupt_reg.db", nullptr, false);
                QVERIFY(bInit.addPack("c78", "C78", "", up, loc, "", "", ""));
                bInit.selectPack("c78");
                QVERIFY(!bInit.saveLocalEntry("e1", "device", "GPU", "S", "FreshRecoveredToken", "device", "", "", "", true, false).isEmpty());
            }
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "corrupt_fts_content");
                db.setDatabaseName(loc);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("UPDATE local_fts_content SET c4 = 'CorruptStaleBody'"));
                QVERIFY(q.exec("SELECT c4 FROM local_fts_content"));
                QVERIFY(q.next());
                QCOMPARE(q.value(0).toString(), QString("CorruptStaleBody"));
                db.close();
            }
            QSqlDatabase::removeDatabase("corrupt_fts_content");

            Backend bReopen(env.path() + "/r12_corrupt_reg.db", nullptr, false);
            bReopen.setLocalSearch("FreshRecoveredToken");
            QCOMPARE(bReopen.localItems().size(), 1);
            bReopen.setLocalSearch("CorruptStaleBody");
            QCOMPARE(bReopen.localItems().size(), 0);
            // F95: Verify shadow table c4 itself was repaired to match local_entries.body.
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "verify_fts_content_repaired");
                db.setDatabaseName(loc);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("SELECT c4 FROM local_fts_content"));
                QVERIFY(q.next());
                QCOMPARE(q.value(0).toString(), QString("FreshRecoveredToken"));
                QVERIFY(!q.next());
                db.close();
            }
            QSqlDatabase::removeDatabase("verify_fts_content_repaired");
        }

        // 3. UI F83: Strict null checks, full-string env_prefix regex, and uncapped skill_name/cli_name (>128 chars).
        {
            const QString packRoot = env.path() + "/packs/f83-pack";
            const QString longSkill = "sk-" + QString(127, 'a'); // 130 chars (>128)
            const QString longCli = "cli-" + QString(126, 'b');  // 130 chars (>128)
            QString up, cli;
            createPackRootWithCli(packRoot, "f83", "F83", longSkill, longCli, "#!/bin/sh\nexit 0\n", &up, &cli);
            const QString cfgPath = env.path() + "/f83_cfg.json";
            QVERIFY(write(packRoot + "/.skillpack-manifest.json",
                          QStringLiteral("{\"schema_version\":1,\"build_config\":{\"pack\":null,\"pack_path\":\"%1\"}}\n")
                              .arg(cfgPath)
                              .toUtf8()));

            const QList<QByteArray> badCfgs = {
                QStringLiteral("{\"pack_id\":null,\"product\":\"f83\",\"skill_name\":\"%1\",\"cli_name\":\"%2\"}").arg(longSkill, longCli).toUtf8(),
                QStringLiteral("{\"pack_id\":\"f83\",\"skill_name\":\"%1\",\"cli_name\":\"%2\",\"env_prefix\":null}").arg(longSkill, longCli).toUtf8(),
                QStringLiteral("{\"pack_id\":\"f83\",\"skill_name\":\"%1\",\"cli_name\":\"%2\",\"env_prefix\":\"PYCLI\\n\"}").arg(longSkill, longCli).toUtf8(),
            };
            for (int i = 0; i < badCfgs.size(); ++i) {
                QVERIFY(write(cfgPath,
                              QStringLiteral("{\"pack_id\":\"f83\",\"skill_name\":\"%1\",\"cli_name\":\"%2\"}").arg(longSkill, longCli).toUtf8()));
                const QString f83Reg = env.path() + QStringLiteral("/r12_f83_bad_%1_reg.db").arg(i);
                const QString f83Loc = env.path() + QStringLiteral("/r12_f83_bad_%1_loc/local.db").arg(i);
                {
                    Backend bSeed(f83Reg, nullptr, false);
                    QVERIFY(bSeed.addPack("f83", "F83", "", up, f83Loc, cli, "", "", "", packRoot));
                }
                QVERIFY(write(cfgPath, badCfgs[i]));
                Backend b(f83Reg, nullptr, false);
                b.selectPack("f83");
                QVERIFY(!b.upstreamHealthy());
                QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            }

            // Valid 130-char skill_name and cli_name are accepted!
            QVERIFY(write(cfgPath,
                          QStringLiteral("{\"pack_id\":\"f83\",\"skill_name\":\"%1\",\"cli_name\":\"%2\"}").arg(longSkill, longCli).toUtf8()));
            const QString homeBinDir = env.home() + "/.local/bin";
            QVERIFY(QDir().mkpath(homeBinDir));
            QVERIFY(QFile::link(cli, homeBinDir + "/" + longCli));
            Backend bGood(env.path() + "/r12_f83_good_reg.db", nullptr, false);
            QVERIFY(bGood.addPack("f83", "F83", "", up, env.path() + "/r12_f83_good_loc/local.db", cli, "", "", "", packRoot));
            bGood.selectPack("f83");
            QVERIFY(bGood.upstreamHealthy());
            QCOMPARE(bGood.packStatus().value("health").toString(), QString("healthy"));
        }

        // 4. UI F84, F86, F87: Existing-entry changed sourceSlug check, literal corpus:foo reverse links, and FTS NULL COALESCE parity.
        {
            const QString up = env.path() + "/r12_f84_up.db";
            const QString loc = env.path() + "/r12_f84_loc/local.db";
            createSyntheticUpstreamDb(up, "f84", "F84", "this-py-skill", "Problem Collision");
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "seed_f84_up");
                db.setDatabaseName(up);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("INSERT INTO problems VALUES (2, 'foo', 'Bare Foo', 'boot-kernel', 'SymFoo', '', 'FixFoo', '', 'low', 'rare', '', 'ok', 'high', '', '', '')"));
                QVERIFY(q.exec("INSERT INTO problems_fts(rowid, symptom, title, cause, fix, tags, problem_id) VALUES (2, 'SymFoo', 'Bare Foo', '', 'FixFoo', '', 2)"));
                QVERIFY(q.exec("INSERT INTO problems VALUES (3, 'corpus:foo', 'Literal Corpus Foo', 'boot-kernel', 'SymCF', '', 'FixCF', '', 'low', 'rare', '', 'ok', 'high', '', '', '')"));
                QVERIFY(q.exec("INSERT INTO problem_sources VALUES (2, 'https://example.invalid/source/2'), (3, 'https://example.invalid/source/3')"));
                QVERIFY(q.exec("INSERT INTO problems_fts(rowid, symptom, title, cause, fix, tags, problem_id) VALUES (3, 'SymCF', 'Literal Corpus Foo', '', 'FixCF', '', 3)"));
                QVERIFY(q.exec("INSERT INTO skills VALUES ('this-py-skill', 'Skill desc', '[\"SKILL.md\"]')"));
                QVERIFY(q.exec("INSERT INTO skill_docs VALUES (2, 'this-py-skill', 'SKILL.md', 'This Py Skill', 'Skill body')"));
                QVERIFY(q.exec("INSERT INTO skill_sections VALUES (2, 'sec-2', 'this-py-skill', 'SKILL.md', 'Sec 2', 1, 1, 'Sec body')"));
                QVERIFY(q.exec("INSERT INTO skill_sections_fts(rowid, heading, skill_name, filename, body, section_id) VALUES (2, 'Sec 2', 'this-py-skill', 'SKILL.md', 'Sec body', 'sec-2')"));
                db.close();
            }
            QSqlDatabase::removeDatabase("seed_f84_up");

            {
                Backend b(env.path() + "/r12_f84_reg.db", nullptr, false);
                QVERIFY(b.addPack("f84", "F84", "", up, loc, "", "", ""));
                b.selectPack("f84");
                QVERIFY(b.upstreamHealthy());

                // Save entry linked to literal 'foo', and another for existing-entry edit test.
                QVERIFY(!b.saveLocalEntry("e-foo", "device", "Linked Foo", "", "BodyFoo", "", "", "foo", "note", true, false, "problem").isEmpty());
                QVERIFY(!b.saveLocalEntry("e-edit", "device", "Editable", "", "OrigBody", "", "", "this-py-skill", "clone", true, false, "problem").isEmpty());

                // F86: Selecting literal 'corpus:foo' MUST NOT return 'e-foo' (which links only to 'foo'), while 'foo' DOES return 'e-foo'.
                QVERIFY(b.openUpstreamBySlug("foo"));
                QCOMPARE(b.selectedUpstream().value("linkedLocal").toList().size(), 1);
                QVERIFY(b.openUpstreamBySlug("corpus:foo"));
                QCOMPARE(b.selectedUpstream().value("linkedLocal").toList().size(), 0);
                // Verify reloadUpstreamList hasLocalLink flags match Core too.
                bool fooHasLink = false;
                bool corpusFooHasLink = false;
                for (const QVariant &v : b.upstreamItems()) {
                    const QVariantMap m = v.toMap();
                    if (m.value("slug").toString() == "foo")
                        fooHasLink = m.value("hasLocalLink").toBool();
                    else if (m.value("slug").toString() == "corpus:foo")
                        corpusFooHasLink = m.value("hasLocalLink").toBool();
                }
                QVERIFY(fooHasLink);
                QVERIFY(!corpusFooHasLink);

                // F84: Existing entry changing sourceSlug to ambiguous 'this-py-skill' (with empty sourceType) is rejected cleanly!
                QCOMPARE(b.saveLocalEntry("e-foo", "device", "Linked Foo", "", "BodyFoo", "", "", "this-py-skill", "note", false, false, ""), QString());
                QVERIFY(b.lastError().contains("ambiguous"));
                b.selectLocal("e-foo");
                QCOMPARE(b.selectedLocal().value("id").toString(), QString("e-foo"));
                QCOMPARE(b.selectedLocal().value("sourceSlug").toString(), QString("foo"));

                // F84: Existing entry changing sourceSlug to missing slug is rejected cleanly!
                QCOMPARE(b.saveLocalEntry("e-foo", "device", "Linked Foo", "", "BodyFoo", "", "", "missing-slug", "note", false, false, ""), QString());
                QVERIFY(b.lastError().contains("no longer exists"));

                // F84: Existing entry keeping unchanged link succeeds even if upstream is deleted/unhealthy!
                QVERIFY(QFile::remove(up));
                QVERIFY(!b.saveLocalEntry("e-edit", "device", "Editable Updated", "", "NewBody", "", "", "this-py-skill", "clone", false, false, "").isEmpty());
            }

            // F87: Insert SQL NULL into local_fts nullable columns where local_entries has '' (notably body='' vs NULL in local_fts):
            // reopening Backend must NOT mark local_fts desynced or fail!
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "f87_null_fts");
                db.setDatabaseName(loc);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("INSERT INTO local_entries VALUES ('e-null', 'device', 'EmptyBody', '', '', '', '', '', '', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z', 1)"));
                QVERIFY(q.exec("SELECT rowid FROM local_entries WHERE id = 'e-null'"));
                QVERIFY(q.next());
                const qint64 nullRid = q.value(0).toLongLong();
                q.prepare("INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) VALUES (?, 'EmptyBody', NULL, NULL, NULL, NULL, 'e-null')");
                q.addBindValue(nullRid);
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase("f87_null_fts");

            Backend bNullCheck(env.path() + "/r12_f84_reg.db", nullptr, false);
            bNullCheck.selectLocal("e-null");
            QCOMPARE(bNullCheck.selectedLocal().value("id").toString(), QString("e-null"));
            // Verify NULL in local_fts was NOT forced into a rebuild (still NULL on local_fts row).
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "f87_chk");
                db.setDatabaseName(loc);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("SELECT body FROM local_fts WHERE entry_id = 'e-null'"));
                QVERIFY(q.next());
                QVERIFY(q.value(0).isNull());
                db.close();
            }
            QSqlDatabase::removeDatabase("f87_chk");
        }
    }

    void markdownRenderingAndSecurity() {
        const QVariantMap darkPal{
            {"background", "#0e0e10"},
            {"surface", "#18181c"},
            {"foreground", "#e6e6e9"},
            {"muted", "#7f849c"},
            {"accent", "#ffd60a"},
            {"border", "#3a3a40"},
            {"red", "#f7768e"},
            {"green", "#9ece6a"},
            {"yellow", "#e0af68"},
            {"orange", "#ff9e64"},
            {"blue", "#7aa2f7"},
            {"magenta", "#bb9af7"},
            {"cyan", "#7dcfff"},
            {"light", false},
            {"fontFamily", "sans-serif"},
            {"monoFamily", "monospace"},
            {"fontSize", 11},
        };

        const QString md = QStringLiteral(
            "# Heading One\n"
            "## Heading Two\n\n"
            "Text with ***both***, **bold**, *italic*, ~~old~~, and `code **not bold**`.\n"
            "Keep snake_case_ident untouched.\n\n"
            "> Quote line 1\n"
            "> Quote line 2\n\n"
            "- item one\n"
            "  1. nested one\n"
            "- [x] done task\n"
            "- [ ] todo task\n\n"
            "| Col A | Col B | Col C |\n"
            "| :--- | :---: | ---: |\n"
            "| `x` | mid | 42 |\n\n"
            "---\n\n"
            "Links: [Safe](https://example.com/docs?a=1&b=2) and "
            "[BadJS](javascript:alert(1)) and [BadFile](file:///etc/passwd) and [BadData](data:text/html,hi).\n"
            "Image: ![diagram alt](https://example.com/pic.png)\n"
            "Raw HTML: <script>alert(1)</script> <img src=x onerror=alert(1)> <iframe src=x></iframe>\n\n"
            "```bash\n"
            "echo \"unclosed fence\"\n");

        const QString html = renderMarkdownToHtml(md, darkPal);
        QVERIFY(html.contains("Heading One"));
        QVERIFY(html.contains("Heading Two"));
        QVERIFY(html.contains("border-bottom:1px solid #3a3a40"));
        QVERIFY(html.contains("<b><i>both</i></b>"));
        QVERIFY(html.contains("<b>bold</b>"));
        QVERIFY(html.contains("<i>italic</i>"));
        QVERIFY(html.contains("line-through"));
        QVERIFY(html.contains("<code "));
        QVERIFY(html.contains("**not bold**"));
        QVERIFY(!html.contains("<i>case</i>"));
        QVERIFY(html.contains("snake_case_ident"));
        QVERIFY(html.contains("Quote line 1<br/>Quote line 2"));
        QVERIFY(html.contains("<ul "));
        QVERIFY(html.contains("<ol "));
        QVERIFY(html.contains("&#9745;"));
        QVERIFY(html.contains("&#9744;"));
        QVERIFY(html.contains("<th align=\"center\""));
        QVERIFY(html.contains("<td align=\"right\""));
        QVERIFY(html.contains("height=\"1\""));

        // Safety checks: only safe http(s) links become <a>; images and raw HTML never emit active tags.
        QVERIFY(html.contains("<a href=\"https://example.com/docs?a=1&amp;b=2\""));
        QVERIFY(!html.contains("href=\"javascript:"));
        QVERIFY(!html.contains("href=\"file:"));
        QVERIFY(!html.contains("href=\"data:"));
        QVERIFY(!html.contains("<img"));
        QVERIFY(!html.contains("<script"));
        QVERIFY(!html.contains("<iframe"));
        QVERIFY(html.contains("&lt;script&gt;alert(1)&lt;/script&gt;"));
        QVERIFY(html.contains("[image: diagram alt]"));
        // Unclosed fence at EOF still renders as a highlighted code card.
        QVERIFY(html.contains("unclosed fence"));
        QVERIFY(html.contains("<pre "));

        // Size cap (>512 KiB) returns safe truncation notice + escaped <pre>.
        const QString oversized = QString(530000, 'a') + "<script>x</script>";
        const QString capHtml = renderMarkdownToHtml(oversized, darkPal);
        QVERIFY(capHtml.contains("512 KiB"));
        QVERIFY(capHtml.contains("<pre "));
        QVERIFY(!capHtml.contains("<script>"));
    }

    void markdownSyntaxHighlighting() {
        const QVariantMap darkPal{
            {"background", "#0e0e10"},
            {"foreground", "#e6e6e9"},
            {"muted", "#7f849c"},
            {"red", "#f7768e"},
            {"green", "#9ece6a"},
            {"yellow", "#e0af68"},
            {"orange", "#ff9e64"},
            {"blue", "#7aa2f7"},
            {"magenta", "#bb9af7"},
            {"cyan", "#7dcfff"},
            {"light", false},
        };
        const QVariantMap lightPal{
            {"background", "#eff1f5"},
            {"foreground", "#1e2028"},
            {"muted", "#6c6f85"},
            {"red", "#d20f39"},
            {"green", "#2b7a1e"},
            {"yellow", "#b56c00"},
            {"orange", "#c84d06"},
            {"blue", "#1e66f5"},
            {"magenta", "#8839ef"},
            {"cyan", "#0e7a82"},
            {"light", true},
        };

        struct Sample {
            QString lang;
            QString code;
        };
        const QList<Sample> samples = {
            {"bash", "# comment\nif true; then echo \"$HOME\" --flag; fi"},
            {"python", "@dec\ndef greet(n):\n    return f\"hi {n}\" # cmt"},
            {"cpp", "#include <QString>\n// cmt\nint f() { return 42; }"},
            {"rust", "#[derive(Debug)]\nfn main() { let x: u32 = 7; println!(\"{}\", x); }"},
            {"json", "{\"key\": \"val\", \"n\": 3, \"ok\": true}"},
            {"toml", "[pack]\nname = \"foo\"\ncount = 9\n# note"},
            {"sql", "-- q\nSELECT id FROM packs WHERE active = 1;"},
            {"diff", "diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new"},
        };
        for (const Sample &s : samples) {
            const QString darkHtml = renderCodeBlockToHtml(s.code, s.lang, darkPal);
            const QString lightHtml = renderCodeBlockToHtml(s.code, s.lang, lightPal);
            QVERIFY2(darkHtml.contains("<span style=\"color:#"), qPrintable(s.lang));
            QVERIFY2(lightHtml.contains("<span style=\"color:#"), qPrintable(s.lang));
            QVERIFY(darkHtml != lightHtml);
            QVERIFY(darkHtml.contains("#0e0e10") || darkHtml.contains("#19191b") || darkHtml.contains("#"));
            QVERIFY(lightHtml.contains("#"));
        }

        // Backend::renderAssetBody dispatches code/config extensions to highlighter and .md to Markdown.
        IsolatedEnvGuard env;
        Backend b(env.path() + "/md_reg.db", nullptr, false);
        const QString pyOut = b.renderAssetBody("def run():\n    return 1\n", "asset:scripts/helper.py", darkPal);
        QVERIFY(pyOut.contains("<pre "));
        QVERIFY(pyOut.contains("#bb9af7")); // python keyword 'def' / 'return'
        const QString shOut = b.renderAssetBody("echo \"$USER\"\n", "install.sh", darkPal);
        QVERIFY(shOut.contains("<pre "));
        QVERIFY(shOut.contains("#ff9e64")); // $USER
        const QString tomlOut = b.renderAssetBody("[pack]\nname = \"demo\"\n", "pack.toml", darkPal);
        QVERIFY(tomlOut.contains("<pre "));
        QVERIFY(tomlOut.contains("#e0af68")); // [pack]
        const QString mdOut = b.renderAssetBody("## Title\n\n**Bold**\n", "SKILL.md", darkPal);
        QVERIFY(mdOut.contains("<b>Bold</b>"));
        QVERIFY(!mdOut.contains("<pre "));
    }

    void qmlMarkdownPreviewToggles() {
        IsolatedEnvGuard env;
        const QString up = env.path() + "/qml_md_up.db";
        const QString loc = env.path() + "/qml_md_loc/local.db";
        createSyntheticUpstreamDb(up, "mdpack", "MD Pack", "p1", "Problem 1");
        {
            QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "seed_qml_md");
            db.setDatabaseName(up);
            QVERIFY(db.open());
            QSqlQuery q(db);
            QVERIFY(q.exec("UPDATE skill_docs SET body = '# Guide\n\n```python\ndef hello():\n    return 42\n```\n' WHERE id = 1"));
            QVERIFY(q.exec("UPDATE problems SET fix = '**Apply** `pacman -Syu`' WHERE id = 1"));
            QVERIFY(q.exec("UPDATE problems_fts SET fix = '**Apply** `pacman -Syu`' WHERE problem_id = 1"));
            db.close();
        }
        QSqlDatabase::removeDatabase("seed_qml_md");

        Backend b(env.path() + "/qml_md_reg.db", nullptr, false);
        QVERIFY(b.addPack("mdpack", "MD Pack", "", up, loc, "", "", ""));
        b.selectPack("mdpack");
        QVERIFY(!b.saveLocalEntry("loc-md", "device", "Local MD", "", "**Bold** `cmd`", "md", "", "", "", true, false).isEmpty());
        b.setUpstreamSection("skills");
        b.selectUpstream("skill:omarchy/SKILL.md");
        b.selectLocal("loc-md");
        QVERIFY2(b.upstreamHealthy(), qPrintable(b.lastError()));
        QCOMPARE(b.selectedUpstream().value("kind").toString(), QString("skill"));
        QVERIFY(b.selectedUpstream().value("body").toString().contains("hello"));

        Theme theme(env.path() + "/missing-theme", nullptr, env.path() + "/missing-hyprctl");
        Translator translator("en");
        QCoreApplication::installTranslator(&translator);
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("translator", &translator);
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &b);
        engine.rootContext()->setContextProperty("initialTab", QString("upstream"));
        engine.load(QUrl("qrc:/Main.qml"));
        QVERIFY(!engine.rootObjects().isEmpty());
        auto *win = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
        QVERIFY(win);
        QVERIFY(QTest::qWaitForWindowExposed(win));
        QCoreApplication::processEvents();

        QQuickItem *bodyPreview = item(win->contentItem(), "bodyPreview");
        QQuickItem *bodyPreviewRaw = item(win->contentItem(), "bodyPreviewRaw");
        QQuickItem *upstreamToggle = item(win->contentItem(), "upstreamRenderToggle");
        QVERIFY(bodyPreview);
        QVERIFY(bodyPreviewRaw);
        QVERIFY(upstreamToggle);
        QVERIFY(bodyPreview->property("visible").toBool());
        QVERIFY(!bodyPreviewRaw->property("visible").toBool());
        QCOMPARE(bodyPreview->property("textFormat").toInt(), int(Qt::RichText));
        QCOMPARE(bodyPreviewRaw->property("textFormat").toInt(), int(Qt::PlainText));
        const QString renderedBodyProp = bodyPreview->property("text").toString();
        QVERIFY2(renderedBodyProp.contains("hello"), qPrintable(renderedBodyProp));
        QVERIFY(renderedBodyProp.contains("monospace"));
        QVERIFY(renderedBodyProp.contains("color:#"));

        QMetaObject::invokeMethod(upstreamToggle, "clicked");
        QCoreApplication::processEvents();
        QVERIFY(!bodyPreview->property("visible").toBool());
        QVERIFY(bodyPreviewRaw->property("visible").toBool());
        QCOMPARE(bodyPreview->property("textFormat").toInt(), int(Qt::RichText));
        QCOMPARE(bodyPreviewRaw->property("textFormat").toInt(), int(Qt::PlainText));
        QVERIFY(bodyPreviewRaw->property("text").toString().startsWith("# Guide"));

        // Switch to Local tab and verify Preview / Edit toggle preserves editBody and editDirty.
        win->setProperty("mode", 1);
        QCoreApplication::processEvents();
        QMetaObject::invokeMethod(win, "loadLocalEditorFromSelection");
        QCoreApplication::processEvents();

        QQuickItem *localField = item(win->contentItem(), "localBodyField");
        QQuickItem *localPreview = item(win->contentItem(), "localBodyPreview");
        QQuickItem *localToggle = item(win->contentItem(), "localPreviewToggle");
        QVERIFY(localField);
        QVERIFY(localPreview);
        QVERIFY(localToggle);
        QVERIFY(localField->property("visible").toBool());
        QVERIFY(!localPreview->property("visible").toBool());

        localField->setProperty("text", QString("**Edited** `inline`"));
        QCoreApplication::processEvents();
        QCOMPARE(win->property("editBody").toString(), QString("**Edited** `inline`"));
        QVERIFY(win->property("editDirty").toBool());

        QMetaObject::invokeMethod(localToggle, "clicked");
        QCoreApplication::processEvents();
        QVERIFY(!localField->property("visible").toBool());
        QVERIFY(localPreview->property("visible").toBool());
        QCOMPARE(localPreview->property("textFormat").toInt(), int(Qt::RichText));
        const QString localPreviewProp = localPreview->property("text").toString();
        QVERIFY(localPreviewProp.contains("Edited"));
        QVERIFY(localPreviewProp.contains("inline"));
        QVERIFY(localPreviewProp.contains("font-weight:700") || localPreviewProp.contains("font-weight:bold") || localPreviewProp.contains("<b>"));
        QCOMPARE(win->property("editBody").toString(), QString("**Edited** `inline`"));
        QVERIFY(win->property("editDirty").toBool());

        QMetaObject::invokeMethod(localToggle, "clicked");
        QCoreApplication::processEvents();
        QVERIFY(localField->property("visible").toBool());
        QVERIFY(!localPreview->property("visible").toBool());
        QCOMPARE(win->property("editBody").toString(), QString("**Edited** `inline`"));
        QVERIFY(win->property("editDirty").toBool());

        QCoreApplication::removeTranslator(&translator);
    }

    void round13ConvergenceAndSecurity() {
        IsolatedEnvGuard env;

        // 1. F82: Existing registry row with empty pack_root="" and cli_path="" still recovers pack_root
        // from upstream_db and rejects missing meta.pack_id across all 4 manifest shapes.
        {
            const QString packRoot = env.path() + "/packs/r13-f82";
            QString up, cli;
            createPackRootWithCli(packRoot, "f82", "F82", "sk82", "cli82", "#!/bin/sh\nexit 0\n", &up, &cli);
            const QString upNoPid = env.path() + "/packs/r13-f82/sk82/data/up_nopid.db";
            QVERIFY(QFile::copy(up, upNoPid));
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "r13_del_pid");
                db.setDatabaseName(upNoPid);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("DELETE FROM meta WHERE key = 'pack_id'"));
                db.close();
            }
            QSqlDatabase::removeDatabase("r13_del_pid");
            QVERIFY(QFile::remove(up));
            QVERIFY(QFile::rename(upNoPid, up));

            const QList<QByteArray> mfs = {
                "{\"schema_version\":1}\n",
                "{\"schema_version\":1,\"build_config\":{}}\n",
                "{\"schema_version\":1,\"build_config\":{\"pack\":null,\"pack_path\":null}}\n",
                "{\"schema_version\":1,\"build_config\":null}\n",
            };
            for (int i = 0; i < mfs.size(); ++i) {
                QVERIFY(write(packRoot + "/.skillpack-manifest.json", mfs[i]));
                const QString reg = env.path() + QStringLiteral("/r13_f82_%1_reg.db").arg(i);
                const QString loc = env.path() + QStringLiteral("/r13_f82_%1_loc/local.db").arg(i);
                {
                    QSqlDatabase rdb = QSqlDatabase::addDatabase("QSQLITE", "r13_seed_reg");
                    rdb.setDatabaseName(reg);
                    QVERIFY(rdb.open());
                    QSqlQuery q(rdb);
                    QVERIFY(q.exec("CREATE TABLE packs ("
                                   "id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                                   "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                                   "pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '', "
                                   "upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '', "
                                   "updated_at TEXT NOT NULL)"));
                    q.prepare("INSERT INTO packs VALUES ('f82', 'F82', '', ?, ?, '', '', '', '', '', '2026-12-15T00:00:00Z')");
                    q.addBindValue(up);
                    q.addBindValue(loc);
                    QVERIFY(q.exec());
                    rdb.close();
                }
                QSqlDatabase::removeDatabase("r13_seed_reg");

                Backend b(reg, nullptr, false);
                b.selectPack("f82");
                QVERIFY(!b.upstreamHealthy());
                QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            }

            // Generic DB without .skillpack-manifest.json stays healthy.
            const QString genUp = env.path() + "/r13_generic.db";
            createSyntheticUpstreamDb(genUp, "", "Generic", "g1", "Generic 1");
            Backend bGen(env.path() + "/r13_gen_reg.db", nullptr, false);
            QVERIFY(bGen.addPack("gen", "Generic", "", genUp, env.path() + "/r13_gen_loc/local.db", "", "", ""));
            bGen.selectPack("gen");
            QVERIFY(bGen.upstreamHealthy());
            QCOMPARE(bGen.packStatus().value("health").toString(), QString("healthy"));
        }

        // 2. F83: Top-level manifest explicit null on pack_id, skill_name, cli_name, env_prefix is rejected.
        {
            const QString packRoot = env.path() + "/packs/r13-f83";
            QString up, cli;
            createPackRootWithCli(packRoot, "f83top", "F83 Top", "sktop", "clitop", "#!/bin/sh\nexit 0\n", &up, &cli);
            const QStringList nullKeys = {"pack_id", "skill_name", "cli_name", "env_prefix"};
            for (const QString &k : nullKeys) {
                QVERIFY(write(packRoot + "/.skillpack-manifest.json", "{\"schema_version\":1,\"pack_id\":\"f83top\"}\n"));
                const QString reg = env.path() + QStringLiteral("/r13_f83_%1_reg.db").arg(k);
                const QString loc = env.path() + QStringLiteral("/r13_f83_%1_loc/local.db").arg(k);
                {
                    Backend bSeed(reg, nullptr, false);
                    QVERIFY(bSeed.addPack("f83top", "F83 Top", "", up, loc, cli, "", "", "", packRoot));
                }
                QVERIFY(write(packRoot + "/.skillpack-manifest.json",
                              QStringLiteral("{\"schema_version\":1,\"%1\":null,"
                                             "\"build_config\":{\"pack\":{\"pack_id\":\"f83top\",\"skill_name\":\"sktop\",\"cli_name\":\"clitop\"}}}\n")
                                  .arg(k)
                                  .toUtf8()));
                Backend b(reg, nullptr, false);
                b.selectPack("f83top");
                QVERIFY(!b.upstreamHealthy());
                QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            }
        }

        // 3. F90: Separate fixed PlainText/RichText controls prevent QML resource-load attempts during Rendered/Raw transitions.
        {
            const QString up = env.path() + "/r13_f90_up.db";
            const QString loc = env.path() + "/r13_f90_loc/local.db";
            createSyntheticUpstreamDb(up, "f90", "F90", "p90", "Raw HTML Probe");
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "seed_f90");
                db.setDatabaseName(up);
                QVERIFY(db.open());
                QSqlQuery q(db);
                const QString dangerHtml = "<img src=\"qrc:/missing-danger.png\">";
                const QString fixHtml = "<img src=\"qrc:/missing-fix.png\">";
                const QString bodyHtml = "<img src=\"qrc:/missing-body.png\">";
                q.prepare("UPDATE problems SET danger = ?, fix = ? WHERE id = 1");
                q.addBindValue(dangerHtml);
                q.addBindValue(fixHtml);
                QVERIFY(q.exec());
                q.prepare("UPDATE problems_fts SET fix = ? WHERE problem_id = 1");
                q.addBindValue(fixHtml);
                QVERIFY(q.exec());
                q.prepare("UPDATE skill_docs SET body = ? WHERE id = 1");
                q.addBindValue(bodyHtml);
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase("seed_f90");

            static QStringList s_capturedWarnings;
            s_capturedWarnings.clear();
            static QtMessageHandler s_prevHandler = nullptr;
            s_prevHandler = qInstallMessageHandler([](QtMsgType type, const QMessageLogContext &ctx, const QString &msg) {
                s_capturedWarnings << msg;
                if (s_prevHandler)
                    s_prevHandler(type, ctx, msg);
            });
            auto restoreMsg = qScopeGuard([] {
                qInstallMessageHandler(s_prevHandler);
                s_prevHandler = nullptr;
            });

            Backend b(env.path() + "/r13_f90_reg.db", nullptr, false);
            QVERIFY(b.addPack("f90", "F90", "", up, loc, "", "", ""));
            b.selectPack("f90");
            b.selectUpstream("corpus:p90");

            Theme theme(env.path() + "/missing-theme", nullptr, env.path() + "/missing-hyprctl");
            Translator translator("en");
            QCoreApplication::installTranslator(&translator);
            auto removeTrans = qScopeGuard([&] { QCoreApplication::removeTranslator(&translator); });

            QQmlApplicationEngine engine;
            engine.rootContext()->setContextProperty("translator", &translator);
            engine.rootContext()->setContextProperty("theme", &theme);
            engine.rootContext()->setContextProperty("backend", &b);
            engine.rootContext()->setContextProperty("initialTab", QString("upstream"));
            engine.load(QUrl("qrc:/Main.qml"));
            QVERIFY(!engine.rootObjects().isEmpty());
            auto *win = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
            QVERIFY(win);
            QVERIFY(QTest::qWaitForWindowExposed(win));
            QCoreApplication::processEvents();

            QQuickItem *upstreamToggle = item(win->contentItem(), "upstreamRenderToggle");
            QQuickItem *fixRich = item(win->contentItem(), "fixText");
            QQuickItem *fixRaw = item(win->contentItem(), "fixTextRaw");
            QQuickItem *bodyRich = item(win->contentItem(), "bodyPreview");
            QQuickItem *bodyRaw = item(win->contentItem(), "bodyPreviewRaw");
            QVERIFY(upstreamToggle && fixRich && fixRaw && bodyRich && bodyRaw);

            // Toggle Rendered -> Raw -> Rendered on corpus, then on skill doc.
            QMetaObject::invokeMethod(upstreamToggle, "clicked");
            QCoreApplication::processEvents();
            QVERIFY(!fixRich->property("visible").toBool());
            QVERIFY(fixRaw->property("visible").toBool());
            QCOMPARE(fixRaw->property("text").toString(), QString("<img src=\"qrc:/missing-fix.png\">"));

            QMetaObject::invokeMethod(upstreamToggle, "clicked");
            QCoreApplication::processEvents();
            QVERIFY(fixRich->property("visible").toBool());
            QVERIFY(!fixRaw->property("visible").toBool());

            b.setUpstreamSection("skills");
            b.selectUpstream("skill:omarchy/SKILL.md");
            QCoreApplication::processEvents();
            QMetaObject::invokeMethod(upstreamToggle, "clicked");
            QCoreApplication::processEvents();
            QCOMPARE(bodyRaw->property("text").toString(), QString("<img src=\"qrc:/missing-body.png\">"));
            QMetaObject::invokeMethod(upstreamToggle, "clicked");
            QCoreApplication::processEvents();
            QVERIFY(bodyRich->property("visible").toBool());

            for (const QString &msg : s_capturedWarnings) {
                QVERIFY2(!msg.contains("Cannot read resource", Qt::CaseInsensitive), qPrintable(msg));
            }
        }

        // 4. F91: Unmatched delimiters stay linear O(n) (<500ms for 100k chars).
        {
            const QVariantMap pal{{"background", "#0e0e10"}, {"foreground", "#e6e6e9"}};
            QElapsedTimer timer;
            timer.start();
            const QString hBr = renderMarkdownToHtml(QString(100000, '['), pal);
            const QString hTkFence = renderMarkdownToHtml(QString(100000, '`'), pal);
            const QString hTkInline = renderMarkdownToHtml(QStringLiteral("a ") + QStringLiteral("`` ` ").repeated(25000), pal);
            const QString hStRule = renderMarkdownToHtml(QString(100000, '*'), pal);
            const QString hStInline = renderMarkdownToHtml(QStringLiteral("a ") + QStringLiteral("**x ").repeated(10000) + QStringLiteral("*"), pal);
            const QString hMix = renderMarkdownToHtml(QStringLiteral("[").repeated(50000) + QStringLiteral("[]("), pal);
            QVERIFY2(timer.elapsed() < 500, qPrintable(QString("Elapsed ms: %1").arg(timer.elapsed())));
            QVERIFY(hBr.contains('['));
            QVERIFY(hTkFence.contains("<pre "));
            QVERIFY(hTkInline.contains('`'));
            QVERIFY(hStRule.contains("height=\"1\""));
            QVERIFY(hStInline.contains('*'));
            QVERIFY(hMix.contains('['));
        }

        // 5. F92: Table expansion bomb (1,024 cols x 4,096 single-cell rows < 512 KiB) hits limits fast with bounded output.
        {
            const QString hdr = QStringLiteral("| h").repeated(1024) + QStringLiteral(" |\n");
            const QString sep = QStringLiteral("| -").repeated(1024) + QStringLiteral(" |\n");
            const QString bodyRows = QStringLiteral("| x |\n").repeated(4096);
            const QString tableBomb = hdr + sep + bodyRows;
            QVERIFY(tableBomb.toUtf8().size() < 524288);

            QElapsedTimer timer;
            timer.start();
            const QString html = renderMarkdownToHtml(tableBomb, {{"background", "#0e0e10"}, {"foreground", "#e6e6e9"}});
            QVERIFY2(timer.elapsed() < 500, qPrintable(QString("Table bomb elapsed ms: %1").arg(timer.elapsed())));
            QVERIFY(html.size() < 2 * 1024 * 1024);
            QVERIFY(html.contains("<pre "));
            QVERIFY(html.contains("65,536 UTF-16"));
        }

        // 6. F93: WCAG >= 4.5:1 contrast ratio enforced on dark fallback and light themes with dark fallback colors.
        {
            auto wcagRatio = [](const QColor &a, const QColor &b) {
                auto lum = [](const QColor &c) {
                    auto ch = [](double s) { return s <= 0.04045 ? s / 12.92 : std::pow((s + 0.055) / 1.055, 2.4); };
                    return 0.2126 * ch(c.redF()) + 0.7152 * ch(c.greenF()) + 0.0722 * ch(c.blueF());
                };
                const double la = lum(a), lb = lum(b);
                return (std::max(la, lb) + 0.05) / (std::min(la, lb) + 0.05);
            };
            auto verifyHtmlColors = [&](const QString &html, const QColor &bg) {
                static const QRegularExpression colorRe(QStringLiteral("(?:^|[;\\s\"])color:(#[0-9a-fA-F]{6})"));
                int count = 0;
                for (auto it = colorRe.globalMatch(html); it.hasNext();) {
                    const QColor fg(it.next().captured(1));
                    QVERIFY(fg.isValid());
                    const double r = wcagRatio(fg, bg);
                    QVERIFY2(r >= 4.5, qPrintable(QString("Low contrast %1 on %2: %3").arg(fg.name(), bg.name()).arg(r)));
                    ++count;
                }
                QVERIFY(count > 0);
            };

            const QVariantMap darkFallbackPal{
                {"background", "#0e0e10"}, {"foreground", "#e6e6e9"}, {"muted", "#5c5c66"},
                {"red", "#f7768e"}, {"green", "#9ece6a"}, {"yellow", "#e0af68"},
                {"orange", "#ff9e64"}, {"blue", "#7aa2f7"}, {"magenta", "#bb9af7"}, {"cyan", "#7dcfff"},
                {"light", false},
            };
            const QVariantMap lightWithDarkFallbacks{
                {"background", "#eff1f5"}, {"foreground", "#1e2028"}, {"muted", "#5c5c66"},
                {"red", "#f7768e"}, {"green", "#9ece6a"}, {"yellow", "#e0af68"},
                {"orange", "#ff9e64"}, {"blue", "#7aa2f7"}, {"magenta", "#bb9af7"}, {"cyan", "#7dcfff"},
                {"light", true},
            };
            const QString sampleCode = "def fn(x):\n    # comment\n    return \"s\" + str(42)\n";
            const QString darkHtml = renderCodeBlockToHtml(sampleCode, "python", darkFallbackPal);
            const QString lightHtml = renderCodeBlockToHtml(sampleCode, "python", lightWithDarkFallbacks);
            // Check against both background and generated code card background (#1a1a1c / #e6e8ec).
            verifyHtmlColors(darkHtml, QColor("#1a1a1c"));
            verifyHtmlColors(darkHtml, QColor("#0e0e10"));
            verifyHtmlColors(lightHtml, QColor("#e6e8ec"));
            verifyHtmlColors(lightHtml, QColor("#eff1f5"));
        }

        // 7. F94: Renderer-generated messages translate via Translator and state 65,536 UTF-16 truncation.
        {
            const QString daLangFile = env.path() + "/da_language";
            QVERIFY(write(daLangFile, "da\n"));
            Translator da(daLangFile);
            QCOMPARE(da.language(), QString("da"));
            QCoreApplication::installTranslator(&da);
            auto removeDa = qScopeGuard([&] { QCoreApplication::removeTranslator(&da); });
            const QVariantMap pal{{"background", "#0e0e10"}, {"foreground", "#e6e6e9"}};
            const QString imgHtml = renderMarkdownToHtml("![](https://x) ![diagram](https://y)", pal);
            QVERIFY(imgHtml.contains("[billede]"));
            QVERIFY(imgHtml.contains("[billede: diagram]"));

            const QString bigMd = renderMarkdownToHtml(QString(530000, 'a'), pal);
            QVERIFY(bigMd.contains("op til 65.536 UTF-16-kodeenheder"));

            const QString bigCode = renderCodeBlockToHtml(QString(530000, 'a'), "python", pal);
            QVERIFY(bigCode.contains("op til 65.536 UTF-16-kodeenheder"));
        }
    }

    void round14ConvergenceAndSecurity() {
        IsolatedEnvGuard env;

        // 1. F82: Missing install.sh AND upstream file symlink aliases still enforce rendered pack identity across all 4 manifest shapes.
        {
            const QString packRoot = env.path() + "/packs/r14-f82";
            QString up, cli;
            createPackRootWithCli(packRoot, "f82r14", "F82 R14", "sk82r", "cli82r", "#!/bin/sh\nexit 0\n", &up, &cli);
            const QString upNoPid = env.path() + "/packs/r14-f82/sk82r/data/upstream_nopid.db";
            QVERIFY(QFile::copy(up, upNoPid));
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "r14_del_pid");
                db.setDatabaseName(upNoPid);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("DELETE FROM meta WHERE key = 'pack_id'"));
                db.close();
            }
            QSqlDatabase::removeDatabase("r14_del_pid");
            QVERIFY(QFile::remove(up));
            QVERIFY(QFile::rename(upNoPid, up));

            const QString aliasUp = env.path() + "/alias_upstream_link.db";
            QVERIFY(QFile::link(up, aliasUp));

            const QList<QByteArray> mfs = {
                "{\"schema_version\":1}\n",
                "{\"schema_version\":1,\"build_config\":{}}\n",
                "{\"schema_version\":1,\"build_config\":{\"pack\":null,\"pack_path\":null}}\n",
                "{\"schema_version\":1,\"build_config\":null}\n",
            };

            // (a) Complete rendered root via upstream file symlink alias with pack_root="" and cli_path="".
            for (int i = 0; i < mfs.size(); ++i) {
                QVERIFY(write(packRoot + "/.skillpack-manifest.json", mfs[i]));
                const QString reg = env.path() + QStringLiteral("/r14_f82_alias_%1_reg.db").arg(i);
                const QString loc = env.path() + QStringLiteral("/r14_f82_alias_%1_loc/local.db").arg(i);
                {
                    QSqlDatabase rdb = QSqlDatabase::addDatabase("QSQLITE", "r14_seed_alias");
                    rdb.setDatabaseName(reg);
                    QVERIFY(rdb.open());
                    QSqlQuery q(rdb);
                    QVERIFY(q.exec("CREATE TABLE packs ("
                                   "id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                                   "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                                   "pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '', "
                                   "upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '', "
                                   "updated_at TEXT NOT NULL)"));
                    q.prepare("INSERT INTO packs VALUES ('f82r14', 'F82 R14', '', ?, ?, '', '', '', '', '', '2026-12-16T00:00:00Z')");
                    q.addBindValue(aliasUp);
                    q.addBindValue(loc);
                    QVERIFY(q.exec());
                    rdb.close();
                }
                QSqlDatabase::removeDatabase("r14_seed_alias");

                Backend b(reg, nullptr, false);
                b.selectPack("f82r14");
                QVERIFY(!b.upstreamHealthy());
                QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            }

            // (b) Missing install.sh with direct upstream path and pack_root="" / cli_path="".
            QVERIFY(QFile::remove(packRoot + "/install.sh"));
            for (int i = 0; i < mfs.size(); ++i) {
                QVERIFY(write(packRoot + "/.skillpack-manifest.json", mfs[i]));
                const QString reg = env.path() + QStringLiteral("/r14_f82_noinst_%1_reg.db").arg(i);
                const QString loc = env.path() + QStringLiteral("/r14_f82_noinst_%1_loc/local.db").arg(i);
                {
                    QSqlDatabase rdb = QSqlDatabase::addDatabase("QSQLITE", "r14_seed_noinst");
                    rdb.setDatabaseName(reg);
                    QVERIFY(rdb.open());
                    QSqlQuery q(rdb);
                    QVERIFY(q.exec("CREATE TABLE packs ("
                                   "id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                                   "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                                   "pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '', "
                                   "upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '', "
                                   "updated_at TEXT NOT NULL)"));
                    q.prepare("INSERT INTO packs VALUES ('f82r14', 'F82 R14', '', ?, ?, '', '', '', '', '', '2026-12-16T00:00:00Z')");
                    q.addBindValue(up);
                    q.addBindValue(loc);
                    QVERIFY(q.exec());
                    rdb.close();
                }
                QSqlDatabase::removeDatabase("r14_seed_noinst");

                Backend b(reg, nullptr, false);
                b.selectPack("f82r14");
                QVERIFY(!b.upstreamHealthy());
                QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            }

            // Generic DB without .skillpack-manifest.json remains healthy.
            const QString genUp = env.path() + "/r14_generic.db";
            createSyntheticUpstreamDb(genUp, "", "Generic", "g1", "Generic 1");
            Backend bGen(env.path() + "/r14_gen_reg.db", nullptr, false);
            QVERIFY(bGen.addPack("gen", "Generic", "", genUp, env.path() + "/r14_gen_loc/local.db", "", "", ""));
            bGen.selectPack("gen");
            QVERIFY(bGen.upstreamHealthy());
            QCOMPARE(bGen.packStatus().value("health").toString(), QString("healthy"));
        }

        // 2. F91: Astra's decreasing backtick runs separated by 'x' (~500k chars) complete in linear time (<200ms).
        {
            QString backtickBomb = QStringLiteral("hello world ");
            for (int len = 995; len >= 1; --len) {
                backtickBomb += QString(len, '`');
                backtickBomb += QLatin1Char('x');
            }
            QVERIFY(backtickBomb.size() > 490000);
            QVERIFY(backtickBomb.size() < 524288);

            QElapsedTimer timer;
            timer.start();
            const QString html = renderMarkdownToHtml(backtickBomb, {{"background", "#0e0e10"}, {"foreground", "#e6e6e9"}});
            QVERIFY2(timer.elapsed() < 200, qPrintable(QString("Backtick bomb elapsed ms: %1").arg(timer.elapsed())));
            QVERIFY(html.contains('`'));
            QVERIFY(!html.contains("65,536 UTF-16"));
        }

        // 3. F92: Complete HTML wrapper checked against 2 MiB and HR/blockquote/heading table cells counted.
        {
            const QVariantMap pal{{"background", "#0e0e10"}, {"foreground", "#e6e6e9"}};
            const QString quoteBomb(349513, '"');
            const QString mdOut = renderMarkdownToHtml(quoteBomb, pal);
            QVERIFY2(mdOut.size() <= 2 * 1024 * 1024, qPrintable(QString("mdOut size: %1").arg(mdOut.size())));
            QVERIFY(mdOut.contains("<pre "));
            QVERIFY(mdOut.contains("up to 65,536 UTF-16 code units"));

            const QString codeOut = renderCodeBlockToHtml(quoteBomb, "", pal);
            QVERIFY2(codeOut.size() <= 2 * 1024 * 1024, qPrintable(QString("codeOut size: %1").arg(codeOut.size())));
            QVERIFY(codeOut.contains("<pre "));
            QVERIFY(codeOut.contains("up to 65,536 UTF-16 code units"));

            const QString hrBomb = QStringLiteral("---\n").repeated(11000);
            QElapsedTimer timer;
            timer.start();
            const QString hrOut = renderMarkdownToHtml(hrBomb, pal);
            QVERIFY2(timer.elapsed() < 200, qPrintable(QString("HR bomb elapsed ms: %1").arg(timer.elapsed())));
            QVERIFY(hrOut.contains("<pre "));
            QVERIFY(hrOut.contains("up to 65,536 UTF-16 code units"));
            QVERIFY(hrOut.count("<td") == 0);
        }

        // 4. F93: WCAG >= 4.5:1 across headerBg, surface, quoteBg, and codeBg on dark & light themes.
        {
            auto wcagRatio = [](const QColor &a, const QColor &b) {
                auto lum = [](const QColor &c) {
                    auto ch = [](double s) { return s <= 0.04045 ? s / 12.92 : std::pow((s + 0.055) / 1.055, 2.4); };
                    return 0.2126 * ch(c.redF()) + 0.7152 * ch(c.greenF()) + 0.0722 * ch(c.blueF());
                };
                const double la = lum(a), lb = lum(b);
                return (std::max(la, lb) + 0.05) / (std::min(la, lb) + 0.05);
            };

            const QVariantMap darkPal{
                {"background", "#0e0e10"}, {"surface", "#26262c"}, {"foreground", "#e6e6e9"},
                {"muted", "#5c5c66"}, {"accent", "#ffd60a"},
                {"red", "#f7768e"}, {"green", "#9ece6a"}, {"yellow", "#e0af68"},
                {"orange", "#ff9e64"}, {"blue", "#7aa2f7"}, {"magenta", "#bb9af7"}, {"cyan", "#7dcfff"},
                {"light", false},
            };
            const QVariantMap lightPal{
                {"background", "#eff1f5"}, {"surface", "#e0e1e5"}, {"foreground", "#1e2028"},
                {"muted", "#5c5c66"}, {"accent", "#1e66f5"},
                {"red", "#f7768e"}, {"green", "#9ece6a"}, {"yellow", "#e0af68"},
                {"orange", "#ff9e64"}, {"blue", "#7aa2f7"}, {"magenta", "#bb9af7"}, {"cyan", "#7dcfff"},
                {"light", true},
            };

            const QString md = QStringLiteral(
                "[surface link](https://example.com)\n\n"
                "> quoted text and [quote link](https://example.com)\n\n"
                "```python\n"
                "def fn(x):\n"
                "    # comment\n"
                "    return \"s\" + str(42)\n"
                "```\n");
            const QString darkHtml = renderMarkdownToHtml(md, darkPal);
            const QString lightHtml = renderMarkdownToHtml(md, lightPal);

            auto verifyRenderedHtmlContrast = [&](const QString &html, const QList<QColor> &mainBgs) {
                // Verify every link outside quote, code-header, code-body, and blockquote foreground against its ACTUAL emitted background.
                static const QRegularExpression spanColorRe(QStringLiteral("(?:^|[;\\s\"])color:(#[0-9a-fA-F]{6})"));

                // Extract actual code header td background + foreground
                static const QRegularExpression headerCellRe(QStringLiteral("<td style=\"[^\"]*border-bottom:1px solid #[0-9a-fA-F]{6};\\s*background-color:(#[0-9a-fA-F]{6});\\s*color:(#[0-9a-fA-F]{6})"));
                for (auto it = headerCellRe.globalMatch(html); it.hasNext();) {
                    const auto m = it.next();
                    const double r = wcagRatio(QColor(m.captured(2)), QColor(m.captured(1)));
                    QVERIFY2(r >= 4.5, qPrintable(QString("Low code header contrast %1 on %2: %3").arg(m.captured(2), m.captured(1)).arg(r)));
                }

                // Extract actual blockquote td background + text/link colors
                static const QRegularExpression quoteCellRe(QStringLiteral("<td style=\"padding:5px 10px;\\s*background-color:(#[0-9a-fA-F]{6});\\s*color:(#[0-9a-fA-F]{6});[^\"]*\">(.*?)</td>"));
                for (auto it = quoteCellRe.globalMatch(html); it.hasNext();) {
                    const auto m = it.next();
                    const QColor qBg(m.captured(1));
                    const double rText = wcagRatio(QColor(m.captured(2)), qBg);
                    QVERIFY2(rText >= 4.5, qPrintable(QString("Low blockquote contrast %1 on %2: %3").arg(m.captured(2), qBg.name()).arg(rText)));
                    for (auto cit = spanColorRe.globalMatch(m.captured(3)); cit.hasNext();) {
                        const QColor fg(cit.next().captured(1));
                        const double r = wcagRatio(fg, qBg);
                        QVERIFY2(r >= 4.5, qPrintable(QString("Low quote-inner contrast %1 on %2: %3").arg(fg.name(), qBg.name()).arg(r)));
                    }
                }

                // Verify all syntax colors inside <pre> against actual emitted code table background
                static const QRegularExpression codeTblRe(
                    QStringLiteral("<table[^>]*background-color:(#[0-9a-fA-F]{6});[^>]*>.*?<pre[^>]*color:(#[0-9a-fA-F]{6});[^\"]*\">(.*?)</pre>"),
                    QRegularExpression::DotMatchesEverythingOption);
                int codeMatches = 0;
                for (auto it = codeTblRe.globalMatch(html); it.hasNext();) {
                    const auto m = it.next();
                    ++codeMatches;
                    const QColor cBg(m.captured(1));
                    const double rBase = wcagRatio(QColor(m.captured(2)), cBg);
                    QVERIFY2(rBase >= 4.5, qPrintable(QString("Low code base contrast %1 on %2: %3").arg(m.captured(2), cBg.name()).arg(rBase)));
                    for (auto cit = spanColorRe.globalMatch(m.captured(3)); cit.hasNext();) {
                        const QColor fg(cit.next().captured(1));
                        const double r = wcagRatio(fg, cBg);
                        QVERIFY2(r >= 4.5, qPrintable(QString("Low syntax contrast %1 on %2: %3").arg(fg.name(), cBg.name()).arg(r)));
                    }
                }
                QVERIFY(codeMatches > 0);

                // Verify main-body links (<p>...) against mainBgs
                static const QRegularExpression pRe(QStringLiteral("<p[^>]*>(.*?)</p>"));
                int pLinks = 0;
                for (auto it = pRe.globalMatch(html); it.hasNext();) {
                    const QString pHtml = it.next().captured(1);
                    for (auto cit = spanColorRe.globalMatch(pHtml); cit.hasNext();) {
                        const QColor fg(cit.next().captured(1));
                        for (const QColor &bg : mainBgs) {
                            const double r = wcagRatio(fg, bg);
                            QVERIFY2(r >= 4.5, qPrintable(QString("Low body contrast %1 on %2: %3").arg(fg.name(), bg.name()).arg(r)));
                        }
                        ++pLinks;
                    }
                }
                QVERIFY(pLinks > 0);
            };

            verifyRenderedHtmlContrast(darkHtml, {QColor("#0e0e10"), QColor("#26262c")});
            verifyRenderedHtmlContrast(lightHtml, {QColor("#eff1f5"), QColor("#e0e1e5")});
        }

        // 5. F94: Short 271-char complexity fallback accurately says "up to 65,536 UTF-16 code units" (EN + DA).
        {
            QString shortHdr = QStringLiteral("| a").repeated(65) + QStringLiteral(" |\n");
            QString shortSep = QStringLiteral("|-").repeated(65) + QStringLiteral("|\n");
            QString shortRow = QStringLiteral("|x").repeated(65) + QStringLiteral("|");
            // Wait: verify compact short input triggers 65-column limit cleanly (< 500 chars).
            const QString shortBomb = shortHdr + shortSep + shortRow;
            QVERIFY(shortBomb.size() < 500);
            const QVariantMap pal{{"background", "#0e0e10"}, {"foreground", "#e6e6e9"}};
            const QString enHtml = renderMarkdownToHtml(shortBomb, pal);
            QVERIFY(enHtml.contains("showing up to 65,536 UTF-16 code units as plain text."));
            QVERIFY(!enHtml.contains("the first 65,536"));

            const QString daLangFile = env.path() + "/r14_da_language";
            QVERIFY(write(daLangFile, "da\n"));
            Translator da(daLangFile);
            QCOMPARE(da.language(), QString("da"));
            QCoreApplication::installTranslator(&da);
            auto removeDa = qScopeGuard([&] { QCoreApplication::removeTranslator(&da); });
            const QString daHtml = renderMarkdownToHtml(shortBomb, pal);
            QVERIFY(daHtml.contains("viser op til 65.536 UTF-16-kodeenheder som ren tekst."));
            QVERIFY(!daHtml.contains("de første"));
        }
    }

    void round15ConvergenceAndSecurity() {
        IsolatedEnvGuard env(false);

        // 1. F82: Outward-pointing auto-discovery alias inside a rendered pack retains rendered root identity.
        {
            const QString packRoot = env.path() + "/packs/r15-outward";
            QVERIFY(QDir().mkpath(packRoot));
            QVERIFY(write(packRoot + "/.skillpack-manifest.json", "{\"schema_version\":1}\n"));

            const QString skillParent = env.path() + "/home/.agents/skills";
            const QString skillAlias = skillParent + "/sk82out";
            QVERIFY(QDir().mkpath(skillParent));
            // Simulate rendered pack living outside home with symlink into ~/.agents/skills,
            // while upstream.db inside rendered pack points outward to external generic DB with missing pack_id.
            const QString renderedSkill = packRoot + "/sk82out";
            QVERIFY(QDir().mkpath(renderedSkill + "/data"));
            const QString extUp = env.path() + "/external_target_upstream.db";
            createSyntheticUpstreamDb(extUp, "ext82", "External 82", "e1", "Ext 1");
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "r15_ext_del_pid");
                db.setDatabaseName(extUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("DELETE FROM meta WHERE key = 'pack_id'"));
                db.close();
            }
            QSqlDatabase::removeDatabase("r15_ext_del_pid");
            QVERIFY(QFile::link(extUp, renderedSkill + "/data/upstream.db"));
            QVERIFY(QFile::link(renderedSkill, skillAlias));

            const QString reg = env.path() + "/r15_auto_reg.db";
            Backend b(reg, nullptr, true);
            QVERIFY(!b.packs().isEmpty());
            b.selectPack(b.packs().first().toMap().value("id").toString());
            QVERIFY(!b.upstreamHealthy());
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
        }

        // 2. F91: Mixed n opening brackets + `x`y + 200*n backticks completes in strict linear/O(n log n) time (<100ms).
        {
            const int n = 2560;
            const QString mixedBomb = QString(n, '[') + QStringLiteral("`x`y") + QString(200 * n, '`');
            QVERIFY(mixedBomb.size() > 514000);
            QVERIFY(mixedBomb.size() < 524288);

            QElapsedTimer timer;
            timer.start();
            const QString html = renderMarkdownToHtml(mixedBomb, {{"background", "#0e0e10"}, {"foreground", "#e6e6e9"}});
            QVERIFY2(timer.elapsed() < 100, qPrintable(QString("Mixed bracket+backtick bomb ms: %1").arg(timer.elapsed())));
            QVERIFY(!html.isEmpty());
            QVERIFY(!html.contains("65,536 UTF-16"));
        }

        // 3. F93: Mid-gray base palettes (#6b6b6b dark, #807b85 light) meet WCAG >= 4.5:1 across all emitted contexts.
        {
            auto wcagRatio = [](const QColor &a, const QColor &b) {
                auto lum = [](const QColor &c) {
                    auto ch = [](double s) { return s <= 0.04045 ? s / 12.92 : std::pow((s + 0.055) / 1.055, 2.4); };
                    return 0.2126 * ch(c.redF()) + 0.7152 * ch(c.greenF()) + 0.0722 * ch(c.blueF());
                };
                const double la = lum(a), lb = lum(b);
                return (std::max(la, lb) + 0.05) / (std::min(la, lb) + 0.05);
            };
            auto assertAllEmittedContrast = [&](const QVariantMap &pal, const QList<QColor> &mainBgs) {
                const QString md = QStringLiteral(
                    "[link](https://example.com)\n\n"
                    "> quote text [qlink](https://example.com) and `qcode`\n\n"
                    "```python\n"
                    "def fn(x):\n"
                    "    # note\n"
                    "    return \"v\" + str(1)\n"
                    "```\n");
                const QString html = renderMarkdownToHtml(md, pal);
                static const QRegularExpression spanColorRe(QStringLiteral("(?:^|[;\\s\"])color:(#[0-9a-fA-F]{6})"));
                static const QRegularExpression headerCellRe(QStringLiteral("<td style=\"[^\"]*background-color:(#[0-9a-fA-F]{6});\\s*color:(#[0-9a-fA-F]{6})"));
                int checked = 0;
                for (auto it = headerCellRe.globalMatch(html); it.hasNext();) {
                    const auto m = it.next();
                    const double r = wcagRatio(QColor(m.captured(2)), QColor(m.captured(1)));
                    QVERIFY2(r >= 4.5, qPrintable(QString("Mid-gray header contrast %1 on %2: %3").arg(m.captured(2), m.captured(1)).arg(r)));
                    ++checked;
                }
                static const QRegularExpression quoteCellRe(QStringLiteral("<td style=\"padding:5px 10px;\\s*background-color:(#[0-9a-fA-F]{6});\\s*color:(#[0-9a-fA-F]{6});[^\"]*\">(.*?)</td>"));
                for (auto it = quoteCellRe.globalMatch(html); it.hasNext();) {
                    const auto m = it.next();
                    const QColor qBg(m.captured(1));
                    QVERIFY2(wcagRatio(QColor(m.captured(2)), qBg) >= 4.5, qPrintable(QString("Mid-gray quote contrast on %1").arg(qBg.name())));
                    static const QRegularExpression linkRe(QStringLiteral("<a [^>]*style=\"color:(#[0-9a-fA-F]{6})"));
                    for (auto lit = linkRe.globalMatch(m.captured(3)); lit.hasNext();) {
                        const QColor fg(lit.next().captured(1));
                        const double r = wcagRatio(fg, qBg);
                        QVERIFY2(r >= 4.5, qPrintable(QString("Mid-gray quote link contrast %1 on %2: %3").arg(fg.name(), qBg.name()).arg(r)));
                        ++checked;
                    }
                }
                static const QRegularExpression codeTblRe(
                    QStringLiteral("<table[^>]*background-color:(#[0-9a-fA-F]{6});[^>]*>.*?<pre[^>]*color:(#[0-9a-fA-F]{6});[^\"]*\">(.*?)</pre>"),
                    QRegularExpression::DotMatchesEverythingOption);
                for (auto it = codeTblRe.globalMatch(html); it.hasNext();) {
                    const auto m = it.next();
                    const QColor cBg(m.captured(1));
                    QVERIFY2(wcagRatio(QColor(m.captured(2)), cBg) >= 4.5, qPrintable(QString("Mid-gray code fg contrast on %1").arg(cBg.name())));
                    for (auto cit = spanColorRe.globalMatch(m.captured(3)); cit.hasNext();) {
                        const QColor fg(cit.next().captured(1));
                        QVERIFY2(wcagRatio(fg, cBg) >= 4.5, qPrintable(QString("Mid-gray syntax contrast %1 on %2").arg(fg.name(), cBg.name())));
                        ++checked;
                    }
                }
                static const QRegularExpression pRe(QStringLiteral("<p[^>]*>(.*?)</p>"));
                for (auto it = pRe.globalMatch(html); it.hasNext();) {
                    for (auto cit = spanColorRe.globalMatch(it.next().captured(1)); cit.hasNext();) {
                        const QColor fg(cit.next().captured(1));
                        for (const QColor &bg : mainBgs) {
                            QVERIFY2(wcagRatio(fg, bg) >= 4.5, qPrintable(QString("Mid-gray main contrast %1 on %2").arg(fg.name(), bg.name())));
                            ++checked;
                        }
                    }
                }
                QVERIFY(checked >= 5);
            };

            assertAllEmittedContrast(
                {{"background", "#6b6b6b"}, {"foreground", "#e6e6e9"}, {"muted", "#7f849c"}, {"light", false}},
                {QColor("#6b6b6b")});
            assertAllEmittedContrast(
                {{"background", "#807b85"}, {"foreground", "#1e2028"}, {"muted", "#6c6f85"}, {"light", true}},
                {QColor("#807b85")});
        }
    }

    void round16ConvergenceAndSecurity() {
        IsolatedEnvGuard env(false);

        // 1. F82: Symlinked installed skill whose data/ points externally still discovers rendered packRoot.
        {
            const QString packRoot = env.path() + "/packs/r16-extdata";
            const QString renderedSkill = packRoot + "/sk82extdata";
            QVERIFY(QDir().mkpath(renderedSkill));
            QVERIFY(write(packRoot + "/.skillpack-manifest.json", "{\"schema_version\":1}\n"));

            const QString extData = env.path() + "/external_data_dir";
            QVERIFY(QDir().mkpath(extData));
            const QString extUp = extData + "/upstream.db";
            createSyntheticUpstreamDb(extUp, "ext82d", "External 82 Data", "e1d", "Ext 1D");
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "r16_ext_del_pid");
                db.setDatabaseName(extUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("DELETE FROM meta WHERE key = 'pack_id'"));
                db.close();
            }
            QSqlDatabase::removeDatabase("r16_ext_del_pid");

            QVERIFY(QFile::link(extData, renderedSkill + "/data"));
            const QString skillParent = env.home() + "/.agents/skills";
            QVERIFY(QDir().mkpath(skillParent));
            QVERIFY(QFile::link(renderedSkill, skillParent + "/sk82extdata"));

            const QString reg = env.path() + "/r16_f82_reg.db";
            Backend b(reg, nullptr, true);
            QVERIFY(!b.packs().isEmpty());
            b.selectPack(b.packs().first().toMap().value("id").toString());
            QVERIFY(!b.upstreamHealthy());
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            QCOMPARE(QFileInfo(b.packStatus().value("packRoot").toString()).canonicalFilePath(),
                     QFileInfo(packRoot).canonicalFilePath());

            QVERIFY(QDir(skillParent).remove("sk82extdata"));
        }

        // 2. F93: Pipe-table headers resolve against headerBg and incompatible background+surface emit bodyBg.
        {
            auto wcagRatio = [](const QColor &a, const QColor &b) {
                auto lum = [](const QColor &c) {
                    auto ch = [](double s) { return s <= 0.04045 ? s / 12.92 : std::pow((s + 0.055) / 1.055, 2.4); };
                    return 0.2126 * ch(c.redF()) + 0.7152 * ch(c.greenF()) + 0.0722 * ch(c.blueF());
                };
                const double la = lum(a), lb = lum(b);
                return (std::max(la, lb) + 0.05) / (std::min(la, lb) + 0.05);
            };
            auto verifyHeadersAndBody = [&](const QVariantMap &pal, bool expectExplicitDivBg) {
                const QString md = QStringLiteral(
                    "| [HLink](https://example.com) `hc` | Plain Header |\n"
                    "| --- | --- |\n"
                    "| [BLink](https://example.com) | cell |\n\n"
                    "- [x] done item and [BodyLink](https://example.com)\n");
                const QString html = renderMarkdownToHtml(md, pal);
                static const QRegularExpression spanColorRe(QStringLiteral("(?:^|[;\\s\"])color:(#[0-9a-fA-F]{6})"));

                static const QRegularExpression thRe(
                    QStringLiteral("<th[^>]*background-color:(#[0-9a-fA-F]{6});[^>]*color:(#[0-9a-fA-F]{6});[^>]*>(.*?)</th>"),
                    QRegularExpression::DotMatchesEverythingOption);
                int thCount = 0;
                for (auto it = thRe.globalMatch(html); it.hasNext();) {
                    const auto m = it.next();
                    ++thCount;
                    const QColor hBg(m.captured(1));
                    QVERIFY2(wcagRatio(QColor(m.captured(2)), hBg) >= 4.5,
                             qPrintable(QString("Low th text contrast %1 on %2").arg(m.captured(2), hBg.name())));
                    QString inner = m.captured(3);
                    static const QRegularExpression codeTagRe(QStringLiteral("<code[^>]*>.*?</code>"), QRegularExpression::DotMatchesEverythingOption);
                    inner.remove(codeTagRe);
                    for (auto cit = spanColorRe.globalMatch(inner); cit.hasNext();) {
                        const QColor fg(cit.next().captured(1));
                        const double r = wcagRatio(fg, hBg);
                        QVERIFY2(r >= 4.5, qPrintable(QString("Low th link contrast %1 on %2: %3").arg(fg.name(), hBg.name()).arg(r)));
                    }
                }
                QCOMPARE(thCount, 2);

                if (expectExplicitDivBg) {
                    static const QRegularExpression rootBgRe(
                        QStringLiteral("^<div style=\"[^\"]*background-color:(#[0-9a-fA-F]{6});"));
                    const auto rm = rootBgRe.match(html);
                    QVERIFY2(rm.hasMatch(), qPrintable(html.left(200)));
                    const QColor actualBodyBg(rm.captured(1));
                    QVERIFY(wcagRatio(QColor("#ffffff"), actualBodyBg) >= 4.5 || wcagRatio(QColor("#000000"), actualBodyBg) >= 4.5);
                    static const QRegularExpression rootColorRe(QStringLiteral("^<div style=\"(?:[^\"]*?[;\\s])?color:(#[0-9a-fA-F]{6});"));
                    const auto cm = rootColorRe.match(html);
                    QVERIFY(cm.hasMatch());
                    QVERIFY2(wcagRatio(QColor(cm.captured(1)), actualBodyBg) >= 4.5,
                             qPrintable(QString("Low root fg %1 on %2").arg(cm.captured(1), actualBodyBg.name())));
                    static const QRegularExpression liRe(QStringLiteral("<li[^>]*>(.*?)</li>"));
                    for (auto lit = liRe.globalMatch(html); lit.hasNext();) {
                        for (auto cit = spanColorRe.globalMatch(lit.next().captured(1)); cit.hasNext();) {
                            const QColor fg(cit.next().captured(1));
                            QVERIFY2(wcagRatio(fg, actualBodyBg) >= 4.5,
                                     qPrintable(QString("Low body item fg %1 on %2").arg(fg.name(), actualBodyBg.name())));
                        }
                    }
                }
            };

            verifyHeadersAndBody({{"background", "#6b6b6b"}, {"foreground", "#e6e6e9"}, {"muted", "#7f849c"}, {"light", false}}, false);
            verifyHeadersAndBody({{"background", "#807b85"}, {"foreground", "#1e2028"}, {"muted", "#6c6f85"}, {"light", true}}, false);
            verifyHeadersAndBody({{"background", "#6b6b6b"}, {"surface", "#807b85"}, {"foreground", "#e6e6e9"}, {"light", false}}, true);
        }

        // 3. F96: Unmatched link paren must NOT suppress subsequent links or images on the same line.
        {
            const QVariantMap pal = {{"background", "#0e0e10"}, {"foreground", "#e6e6e9"}};
            const QString linkHtml = renderMarkdownToHtml(QStringLiteral("[broken](unfinished [valid](https://example.com)"), pal);
            QVERIFY2(linkHtml.contains(QStringLiteral("<a href=\"https://example.com\"")), qPrintable(linkHtml));

            const QString imgHtml = renderMarkdownToHtml(QStringLiteral("[broken](unfinished ![img](https://example.com/a.png)"), pal);
            QVERIFY2(imgHtml.contains(QStringLiteral("[image: img]")), qPrintable(imgHtml));

            const QString nestedHtml = renderMarkdownToHtml(QStringLiteral("[wiki](https://en.wikipedia.org/wiki/Foo_(bar))"), pal);
            QVERIFY2(nestedHtml.contains(QStringLiteral("href=\"https://en.wikipedia.org/wiki/Foo_(bar)\"")), qPrintable(nestedHtml));
        }

        // 4. F97: Schema-invalid earlier auto-discovered pack with same pack_id must not block later valid pack.
        {
            const QString skillsRoot = env.home() + "/.agents/skills";
            QVERIFY(QDir().mkpath(skillsRoot + "/aaa-bad97/data"));
            QVERIFY(QDir().mkpath(skillsRoot + "/zzz-good97/data"));
            const QString badUp = skillsRoot + "/aaa-bad97/data/upstream.db";
            const QString goodUp = skillsRoot + "/zzz-good97/data/upstream.db";
            createSyntheticUpstreamDb(badUp, "p97", "Bad 97", "p1", "Title 1");
            createSyntheticUpstreamDb(goodUp, "p97", "Good 97", "p2", "Title 2");
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "r16_bad_schema99");
                db.setDatabaseName(badUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("UPDATE meta SET value = '99' WHERE key = 'schema_version'"));
                db.close();
            }
            QSqlDatabase::removeDatabase("r16_bad_schema99");

            const QString reg = env.path() + "/r16_f97_reg.db";
            Backend b(reg, nullptr, true);
            QCOMPARE(b.packs().size(), 1);
            const QVariantMap p = b.packs().first().toMap();
            QCOMPARE(p.value("id").toString(), QString("p97"));
            QCOMPARE(p.value("name").toString(), QString("Good 97"));
            b.selectPack("p97");
            QVERIFY(b.upstreamHealthy());
            QCOMPARE(b.packStatus().value("health").toString(), QString("healthy"));

            QVERIFY(QDir(skillsRoot + "/aaa-bad97").removeRecursively());
            QVERIFY(QDir(skillsRoot + "/zzz-good97").removeRecursively());
        }

        // 5. F98: External atomic upstream.db replacement reopens SQLite connection so status/hash stay consistent.
        {
            const QString packDir = env.path() + "/f98-pack";
            QVERIFY(QDir().mkpath(packDir));
            const QString up = packDir + "/upstream.db";
            const QString loc = env.path() + "/f98-local/local.db";
            const QString reg = env.path() + "/r16_f98_reg.db";
            createSyntheticUpstreamDb(up, "p98", "Pack 98", "s98-old", "Old Title");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p98", "Pack 98", "", up, loc, "", "", "", ""));
            b.setUpstreamSection("corpus");
            QVERIFY(b.upstreamHealthy());
            QCOMPARE(b.packStatus().value("corpusCount").toInt(), 1);
            const QString oldSha = b.packStatus().value("upstreamSha256").toString();

            const QString tmpNew = packDir + "/upstream.db.tmp";
            createSyntheticUpstreamDb(tmpNew, "p98", "Pack 98", "s98-new", "New Title");
            const QString newCorpusSha = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210";
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "r16_swap_good");
                db.setDatabaseName(tmpNew);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("UPDATE meta SET value = '" + newCorpusSha + "' WHERE key = 'corpus_sha256'"));
                QVERIFY(q.exec("UPDATE meta SET value = '42' WHERE key = 'corpus_count'"));
                db.close();
            }
            QSqlDatabase::removeDatabase("r16_swap_good");
            QVERIFY(std::rename(QFile::encodeName(tmpNew).constData(), QFile::encodeName(up).constData()) == 0);

            b.runVerifyHash();
            const QString swappedSha = b.packStatus().value("upstreamSha256").toString();
            QVERIFY(swappedSha != oldSha);
            QCOMPARE(b.packStatus().value("corpusSha256").toString(), newCorpusSha);
            QCOMPARE(b.packStatus().value("corpusCount").toInt(), 42);
            QVERIFY(b.packStatus().value("upstreamIntegrityOk").toBool());
            QVERIFY(!b.upstreamItems().isEmpty());
            QCOMPARE(b.upstreamItems().first().toMap().value("title").toString(), QString("New Title"));

            // Now atomically replace with an unsupported schema_version = 99 DB.
            const QString tmpBad = packDir + "/upstream.db.bad";
            createSyntheticUpstreamDb(tmpBad, "p98", "Pack 98", "s98-bad", "Bad Schema");
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "r16_swap_bad");
                db.setDatabaseName(tmpBad);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("UPDATE meta SET value = '99' WHERE key = 'schema_version'"));
                db.close();
            }
            QSqlDatabase::removeDatabase("r16_swap_bad");
            QVERIFY(std::rename(QFile::encodeName(tmpBad).constData(), QFile::encodeName(up).constData()) == 0);

            b.runVerifyHash();
            QVERIFY(b.packStatus().value("upstreamSha256").toString() != swappedSha);
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());
            QVERIFY(!b.packStatus().value("upstreamIntegrityOk").toBool());
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
        }
    }

    void round17ConvergenceAndSecurity() {
        IsolatedEnvGuard env(false);

        // 1. F82: OPINIONATED_UPSTREAM_DB pointing to external DB does not mask rendered alias packRoot.
        {
            const QString packRoot = env.path() + "/packs/r17-extenv";
            const QString renderedSkill = packRoot + "/sk82env";
            QVERIFY(QDir().mkpath(renderedSkill));
            QVERIFY(write(packRoot + "/.skillpack-manifest.json", "{\"schema_version\":1}\n"));

            const QString extData = env.path() + "/ext_env_data";
            QVERIFY(QDir().mkpath(extData));
            const QString extUp = extData + "/upstream.db";
            createSyntheticUpstreamDb(extUp, "ext82e", "Ext 82 Env", "e1e", "Ext 1E");
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "r17_ext_del_pid");
                db.setDatabaseName(extUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("DELETE FROM meta WHERE key = 'pack_id'"));
                db.close();
            }
            QSqlDatabase::removeDatabase("r17_ext_del_pid");

            QVERIFY(QFile::link(extData, renderedSkill + "/data"));
            const QString skillsDir = env.home() + "/.agents/skills";
            QVERIFY(QDir().mkpath(skillsDir));
            QVERIFY(QFile::link(renderedSkill, skillsDir + "/sk82env"));
            qputenv("OPINIONATED_UPSTREAM_DB", extUp.toUtf8());

            const QString reg = env.path() + "/r17_f82_reg.db";
            Backend b(reg, nullptr, true);
            qunsetenv("OPINIONATED_UPSTREAM_DB");
            QVERIFY(!b.packs().isEmpty());
            b.selectPack(b.packs().first().toMap().value("id").toString());
            QVERIFY(!b.upstreamHealthy());
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            QCOMPARE(QFileInfo(b.packStatus().value("packRoot").toString()).canonicalFilePath(),
                     QFileInfo(packRoot).canonicalFilePath());

            QVERIFY(QDir(skillsDir).remove("sk82env"));
        }

        // 2. F99: Concurrent edit CAS digest check rejects stale save and preserves newer revision; sequential save succeeds.
        {
            const QString up = env.path() + "/f99_up.db";
            const QString loc = env.path() + "/f99_loc/local.db";
            const QString reg = env.path() + "/r17_f99_reg.db";
            createSyntheticUpstreamDb(up, "p99", "Pack 99", "s99", "Title 99");

            Backend b1(reg, nullptr, false);
            QVERIFY(b1.addPack("p99", "Pack 99", "", up, loc, "", "", "", ""));
            const QString eid = b1.saveLocalEntryForPack("p99", up, loc, "entry-99", "logbook",
                                                         "Initial Title", "sum", "Initial Body",
                                                         "tag1", "", "", "", true, false, "");
            QVERIFY(!eid.isEmpty());

            Backend b2(reg, nullptr, false);
            b2.selectLocal(eid);
            const QString staleDbId = b2.activeLocalDbIdentity();
            const QString staleUpdatedAt = b2.selectedLocal().value("updatedAt").toString();
            const QString staleDigest = b2.selectedLocal().value("revisionDigest").toString();
            QVERIFY(!staleDbId.isEmpty());
            QVERIFY(!staleUpdatedAt.isEmpty());
            QVERIFY(!staleDigest.isEmpty());

            // Editor 1 updates first with its valid digest.
            b1.selectLocal(eid);
            const QString s1 = b1.saveLocalEntryForPack(
                "p99", up, loc, eid, "logbook", "Editor 1 Title", "sum1", "Editor 1 Body",
                "tag1", "", "", "", false, false, "",
                b1.activeLocalDbIdentity(),
                b1.selectedLocal().value("updatedAt").toString(),
                b1.selectedLocal().value("revisionDigest").toString());
            QCOMPARE(s1, eid);

            // Editor 2 attempts to save using stale CAS tokens -> must fail and preserve Editor 1's body.
            const QString s2 = b2.saveLocalEntryForPack(
                "p99", up, loc, eid, "logbook", "Editor 2 Stale", "sum2", "Editor 2 Clobber",
                "tag1", "", "", "", false, false, "",
                staleDbId, staleUpdatedAt, staleDigest);
            QVERIFY(s2.isEmpty());
            QVERIFY(b2.lastError().contains("changed since editor opened"));
            b2.reloadLocalList();
            b2.selectLocal(eid);
            QCOMPARE(b2.selectedLocal().value("title").toString(), QString("Editor 1 Title"));
            QCOMPARE(b2.selectedLocal().value("body").toString(), QString("Editor 1 Body"));

            // Also verify QML saveCurrentLocal consecutive saves track updated CAS tokens cleanly.
            Theme theme(env.path() + "/missing-theme", nullptr, env.path() + "/missing-hyprctl");
            Translator translator("en");
            QQmlApplicationEngine engine;
            engine.rootContext()->setContextProperty("backend", &b2);
            engine.rootContext()->setContextProperty("theme", &theme);
            engine.rootContext()->setContextProperty("translator", &translator);
            engine.rootContext()->setContextProperty("initialTab", "local");
            engine.load(QUrl(QStringLiteral("qrc:/Main.qml")));
            QVERIFY(!engine.rootObjects().isEmpty());
            QObject *win = engine.rootObjects().first();
            QVERIFY(QMetaObject::invokeMethod(win, "loadLocalEditorFromSelection"));
            win->setProperty("editBody", QStringLiteral("QML Save Pass 1"));
            win->setProperty("editDirty", true);
            QVariant ok1 = false;
            QVERIFY(QMetaObject::invokeMethod(win, "saveCurrentLocal", Q_RETURN_ARG(QVariant, ok1)));
            QVERIFY(ok1.toBool());
            win->setProperty("editBody", QStringLiteral("QML Save Pass 2"));
            win->setProperty("editDirty", true);
            QVariant ok2 = false;
            QVERIFY(QMetaObject::invokeMethod(win, "saveCurrentLocal", Q_RETURN_ARG(QVariant, ok2)));
            QVERIFY(ok2.toBool());
            QCOMPARE(b2.selectedLocal().value("body").toString(), QString("QML Save Pass 2"));
        }

        // 3. F100: Reopened upstream DB emits activePackChanged and switches away from vanished section.
        {
            const QString packDir = env.path() + "/f100-pack";
            QVERIFY(QDir().mkpath(packDir));
            const QString up = packDir + "/upstream.db";
            const QString loc = env.path() + "/f100-local/local.db";
            const QString reg = env.path() + "/r17_f100_reg.db";
            createSyntheticUpstreamDb(up, "p100", "Pack 100", "s100", "Corpus Only");
            {
                // Make initial DB corpus-only by emptying skills tables and removing them cleanly via DROP.
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "r17_drop_sk1");
                db.setDatabaseName(up);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("DROP TABLE skill_sections_fts"));
                QVERIFY(q.exec("DROP TABLE skill_sections"));
                QVERIFY(q.exec("DROP TABLE skill_docs"));
                QVERIFY(q.exec("DROP TABLE skills"));
                QVERIFY(q.exec("UPDATE meta SET value = '0' WHERE key IN ('skill_count','doc_count')"));
                db.close();
            }
            QSqlDatabase::removeDatabase("r17_drop_sk1");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p100", "Pack 100", "", up, loc, "", "", "", ""));
            QVERIFY(b.hasProblems());
            QVERIFY(!b.hasSkills());
            QCOMPARE(b.upstreamSection(), QString("corpus"));

            // Create replacement DB that is skills-only (no problems table).
            const QString tmpSk = packDir + "/upstream.db.skills";
            createSyntheticUpstreamDb(tmpSk, "p100", "Pack 100", "s100b", "Unused");
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "r17_drop_pr2");
                db.setDatabaseName(tmpSk);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("DROP TABLE problems_fts"));
                QVERIFY(q.exec("DROP TABLE problem_tags"));
                QVERIFY(q.exec("DROP TABLE problem_sources"));
                QVERIFY(q.exec("DROP TABLE problems"));
                QVERIFY(q.exec("DROP TABLE categories"));
                QVERIFY(q.exec("UPDATE meta SET value = '0' WHERE key = 'corpus_count'"));
                db.close();
            }
            QSqlDatabase::removeDatabase("r17_drop_pr2");
            QVERIFY(std::rename(QFile::encodeName(tmpSk).constData(), QFile::encodeName(up).constData()) == 0);

            int activePackSignals = 0;
            QObject::connect(&b, &Backend::activePackChanged, &b, [&]() { ++activePackSignals; });
            b.runVerifyHash();
            QVERIFY(activePackSignals >= 1);
            QVERIFY(!b.hasProblems());
            QVERIFY(b.hasSkills());
            QCOMPARE(b.upstreamSection(), QString("skills"));
        }

        // 4. F101: openUpstreamBySlug() resolves unambiguous bare skill, section ID, and asset names, and rejects ambiguous slugs.
        {
            const QString up = env.path() + "/f101_up.db";
            const QString loc = env.path() + "/f101_loc/local.db";
            const QString reg = env.path() + "/r17_f101_reg.db";
            createSyntheticUpstreamDb(up, "p101", "Pack 101", "prob-101", "Problem 101");
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", "r17_f101_seed");
                db.setDatabaseName(up);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("INSERT INTO assets VALUES ('my-asset.sh', 'omarchy', 'assets/my-asset.sh', 493, '092c79e8f80e559e404bcf660c48f3522b67aba9ff1484b0367e1a4ddef7431d', 4, X'6563686f')"));
                // Also insert ambiguous slug shared between skills and assets.
                QVERIFY(q.exec("INSERT INTO assets VALUES ('shared-slug', 'omarchy', 'assets/shared-slug', 493, '092c79e8f80e559e404bcf660c48f3522b67aba9ff1484b0367e1a4ddef7431d', 4, X'6563686f')"));
                QVERIFY(q.exec("INSERT INTO skills VALUES ('shared-slug', 'Shared Skill', '[\"SKILL.md\"]')"));
                QVERIFY(q.exec("INSERT INTO skill_docs VALUES (2, 'shared-slug', 'SKILL.md', 'Shared Skill', '# Shared')"));
                QVERIFY(q.exec("UPDATE meta SET value = '2' WHERE key IN ('skill_count','doc_count','asset_count')"));
                db.close();
            }
            QSqlDatabase::removeDatabase("r17_f101_seed");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p101", "Pack 101", "", up, loc, "", "", "", ""));
            QVERIFY(b.openUpstreamBySlug("omarchy"));
            QCOMPARE(b.upstreamSection(), QString("skills"));
            QCOMPARE(b.selectedUpstreamId(), QString("skill:omarchy/SKILL.md"));

            QVERIFY(b.openUpstreamBySlug("omarchy:SKILL.md#1"));
            QCOMPARE(b.upstreamSection(), QString("skills"));
            QCOMPARE(b.selectedUpstreamId(), QString("skill:omarchy/SKILL.md"));

            QVERIFY(b.openUpstreamBySlug("my-asset.sh"));
            QCOMPARE(b.upstreamSection(), QString("assets"));
            QCOMPARE(b.selectedUpstreamId(), QString("asset:my-asset.sh"));

            QVERIFY(b.openUpstreamBySlug("prob-101"));
            QCOMPARE(b.upstreamSection(), QString("corpus"));
            QCOMPARE(b.selectedUpstreamId(), QString("corpus:prob-101"));

            QVERIFY(!b.openUpstreamBySlug("shared-slug"));
        }
    }

    void round18ConvergenceAndSecurity() {
        IsolatedEnvGuard env(false);

        // 1. F99 + F102: Filtered kind-change save preserves CAS revision in Main.qml & dirty Archive opens confirmDiscardDialog.
        {
            const QString reg = env.path() + "/r18_qml_reg.db";
            const QString up = env.path() + "/r18_qml_up.db";
            const QString loc = env.path() + "/r18_qml_loc/local.db";
            createSyntheticUpstreamDb(up, "p99", "Pack 99", "slug-99", "Problem 99");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p99", "Pack 99", "", up, loc, "", "", "", ""));
            b.selectPack("p99");
            QCOMPARE(b.saveLocalEntry("e-f99", "override", "F99 Initial", "Sum", "Body", "override", "", "", "", true), QString("e-f99"));
            QCOMPARE(b.saveLocalEntry("e-f102", "device", "F102 Active", "Sum", "Body", "device", "", "", "", true), QString("e-f102"));

            Theme theme(env.path() + "/missing-theme", nullptr, env.path() + "/missing-hyprctl");
            Translator translator("en");
            QQmlApplicationEngine engine;
            engine.rootContext()->setContextProperty("translator", &translator);
            engine.rootContext()->setContextProperty("theme", &theme);
            engine.rootContext()->setContextProperty("backend", &b);
            engine.rootContext()->setContextProperty("initialTab", QString("local"));
            engine.load(QUrl("qrc:/Main.qml"));
            QVERIFY(!engine.rootObjects().isEmpty());
            auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
            QVERIFY(window);
            QVERIFY(QTest::qWaitForWindowExposed(window));

            // Filter to "override", load e-f99, change kind to "device" so it filters out after save.
            b.setLocalKindFilter("override");
            b.selectLocal("e-f99");
            QMetaObject::invokeMethod(window, "loadLocalEditorFromSelection");
            const QString rev1 = window->property("editOriginalDigest").toString();
            QVERIFY(!rev1.isEmpty());
            window->setProperty("editKind", QString("device"));
            window->setProperty("editTitle", QString("F99 Reclassified"));
            window->setProperty("editDirty", true);
            auto *saveBtn = item(window->contentItem(), "saveLocalBtn");
            QVERIFY(saveBtn);
            QMetaObject::invokeMethod(saveBtn, "clicked");
            QCOMPARE(b.selectedLocalId(), QString());
            QVERIFY(!window->property("editDirty").toBool());
            const QString rev2 = window->property("editOriginalDigest").toString();
            QVERIFY(!rev2.isEmpty());
            QVERIFY(rev2 != rev1);
            QCOMPARE(rev2, b.lastSavedLocalRevision().value("revisionDigest").toString());

            // Second save while still filtered out succeeds because rev2 matches DB.
            window->setProperty("editTitle", QString("F99 Second Save"));
            window->setProperty("editDirty", true);
            QMetaObject::invokeMethod(saveBtn, "clicked");
            QCOMPARE(b.lastError(), QString());
            const QString rev3 = window->property("editOriginalDigest").toString();
            QVERIFY(!rev3.isEmpty());
            QVERIFY(rev3 != rev2);

            // Concurrent external write invalidates rev3; stale UI save must fail closed via CAS.
            {
                const QString cname = "concurrent_ext_f99";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE local_entries SET title = 'Concurrent Writer', updated_at = '2026-12-16T23:59:59Z' WHERE id = 'e-f99'"));
                    QVERIFY(q.exec("UPDATE local_fts SET title = 'Concurrent Writer' WHERE entry_id = 'e-f99'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            window->setProperty("editTitle", QString("Stale Overwrite Attempt"));
            window->setProperty("editDirty", true);
            QMetaObject::invokeMethod(saveBtn, "clicked");
            QVERIFY(!b.lastError().isEmpty());
            b.setLocalKindFilter("all");
            b.selectLocal("e-f99");
            QCOMPARE(b.selectedLocal().value("title").toString(), QString("Concurrent Writer"));

            // F102: Dirty edit + Archive opens confirmDiscardDialog without flipping active.
            b.selectLocal("e-f102");
            QMetaObject::invokeMethod(window, "loadLocalEditorFromSelection");
            window->setProperty("editTitle", QString("Dirty Before Archive"));
            window->setProperty("editDirty", true);
            auto *archBtn = item(window->contentItem(), "archiveLocalBtn");
            auto *discardDlg = window->findChild<QObject *>("confirmDiscardDialog");
            QVERIFY(archBtn);
            QVERIFY(discardDlg);
            QMetaObject::invokeMethod(archBtn, "clicked");
            QTRY_VERIFY(discardDlg->property("opened").toBool());
            QVERIFY(b.selectedLocal().value("active").toBool());

            // Cancel preserves dirty state and active == true.
            QMetaObject::invokeMethod(discardDlg, "reject");
            QTRY_VERIFY(!discardDlg->property("visible").toBool());
            QVERIFY(window->property("editDirty").toBool());
            QCOMPARE(window->property("editTitle").toString(), QString("Dirty Before Archive"));
            QVERIFY(b.selectedLocal().value("active").toBool());

            // Archive again -> Discard discards edit and archives the entry.
            QMetaObject::invokeMethod(archBtn, "clicked");
            QTRY_VERIFY(discardDlg->property("opened").toBool());
            auto *discardBtn = window->findChild<QObject *>("discardDiscardBtn");
            QVERIFY(discardBtn);
            QMetaObject::invokeMethod(discardBtn, "clicked");
            QTRY_VERIFY(!discardDlg->property("visible").toBool());
            QVERIFY(!window->property("editDirty").toBool());
            b.selectLocal("e-f102");
            QVERIFY(!b.selectedLocal().value("active").toBool());
        }

        // 2. F82 + F98: Registry row lacking pack_root recovers rendered packRoot via installed skill alias
        // (including symlinked skill alias) and missing pack_id in manifest degrades cleanly.
        {
            const QString packRoot82 = env.path() + "/packs/r18-f82";
            QString up82, cliPath;
            createPackRootWithCli(packRoot82, "p82", "Pack 82", "p82-alias", "p82pack", "#!/bin/sh\nexit 0\n", &up82, &cliPath);
            const QString renderedSkill82 = packRoot82 + "/p82-alias";
            const QString skillsParent = env.home() + "/.agents/skills";
            QVERIFY(QDir().mkpath(skillsParent));
            const QString aliasLink = skillsParent + "/p82-alias";
            QVERIFY(QFile::link(renderedSkill82, aliasLink));
            const QString aliasUp = aliasLink + "/data/upstream.db";
            const QString localBinDir = env.home() + "/.local/bin";
            QVERIFY(QDir().mkpath(localBinDir));
            const QString binLink = localBinDir + "/p82pack";
            QVERIFY(QFile::link(cliPath, binLink));

            const QString reg = env.path() + "/r18_f82_reg.db";
            const QString loc = env.path() + "/r18_f82_loc/local.db";
            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p82", "Pack 82", "", aliasUp, loc, cliPath, "", "", ""));
            {
                const QString cname = "clear_pr_f82";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE packs SET pack_root = '' WHERE id = 'p82'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            Backend bRecovered(reg, nullptr, false);
            QVERIFY2(bRecovered.selectPack("p82"), qPrintable(bRecovered.lastError()));
            QCOMPARE(bRecovered.packStatus().value("packRoot").toString(), QFileInfo(packRoot82).canonicalFilePath());
            QVERIFY(bRecovered.upstreamHealthy());
            QCOMPARE(bRecovered.packStatus().value("health").toString(), QString("healthy"));

            QVERIFY(write(packRoot82 + "/.skillpack-manifest.json", "{\"pack_id\":\"wrong-pack\"}\n"));
            bRecovered.refreshAll();
            QVERIFY(!bRecovered.upstreamHealthy());
            QCOMPARE(bRecovered.packStatus().value("health").toString(), QString("degraded"));

            QVERIFY(QFile::remove(binLink));
            QVERIFY(QFile::remove(aliasLink));
            QVERIFY(QDir(packRoot82).removeRecursively());
        }

        // 3. F100: applyPostProcessRegistryReload after atomic DB swap updates upstream section filters & emits activePackChanged.
        {
            const QString packDir = env.path() + "/f100-pack";
            QVERIFY(QDir().mkpath(packDir));
            const QString up = packDir + "/upstream.db";
            const QString tmpUp = packDir + "/upstream.db.tmp";
            const QString loc = env.path() + "/f100-loc/local.db";
            const QString reg = env.path() + "/r18_f100_reg.db";
            createSyntheticUpstreamDb(up, "p100", "Pack 100", "prob-100", "Corpus Only");
            {
                const QString cname = "seed_f100_corpus";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(up);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DROP TABLE IF EXISTS skill_sections_fts"));
                    QVERIFY(q.exec("DROP TABLE IF EXISTS skill_sections"));
                    QVERIFY(q.exec("DROP TABLE IF EXISTS skill_docs"));
                    QVERIFY(q.exec("DROP TABLE IF EXISTS skills"));
                    QVERIFY(q.exec("UPDATE meta SET value = '0' WHERE key = 'skill_count'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p100", "Pack 100", "", up, loc, "", "", "", ""));
            QCOMPARE(b.upstreamSection(), QString("corpus"));

            createSyntheticUpstreamDb(tmpUp, "p100", "Pack 100", "unused", "Unused");
            {
                const QString cname = "seed_f100_skills";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(tmpUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DROP TABLE IF EXISTS categories"));
                    QVERIFY(q.exec("DROP TABLE IF EXISTS problem_tags"));
                    QVERIFY(q.exec("DROP TABLE IF EXISTS problem_sources"));
                    QVERIFY(q.exec("DROP TABLE IF EXISTS problems_fts"));
                    QVERIFY(q.exec("DROP TABLE IF EXISTS problems"));
                    QVERIFY(q.exec("UPDATE meta SET value = '0' WHERE key = 'corpus_count'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QFile::remove(up);
            QVERIFY(QFile::rename(tmpUp, up));

            QSignalSpy spy(&b, &Backend::activePackChanged);
            b.applyPostProcessRegistryReload(b.m_activePack, {}, true, false, false, {}, {});
            QVERIFY(spy.count() >= 1);
            QVERIFY(!b.hasProblems());
            QVERIFY(b.hasSkills());
            QCOMPARE(b.upstreamSection(), QString("skills"));
        }

        // 4. F101: Builder-format skill_sections.section_id ('skill:omarchy#overview') works before splitting prefix.
        {
            const QString up = env.path() + "/f101_up.db";
            const QString loc = env.path() + "/f101_loc/local.db";
            const QString reg = env.path() + "/r18_f101_reg.db";
            createSyntheticUpstreamDb(up, "p101b", "Pack 101b", "prob-101b", "Corpus 101b");
            {
                const QString cname = "seed_f101_sec";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(up);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE skill_sections SET section_id = 'skill:omarchy#overview' WHERE id = 1"));
                    QVERIFY(q.exec("UPDATE skill_sections_fts SET section_id = 'skill:omarchy#overview'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p101b", "Pack 101b", "", up, loc, "", "", "", ""));
            QCOMPARE(b.saveLocalEntry("e-f101", "override", "Section override", "Sum", "Body", "omarchy", "", "skill:omarchy#overview", "override", true, false, "section"), QString("e-f101"));
            QCOMPARE(b.lastError(), QString());
            QVERIFY(b.openUpstreamBySlug("skill:omarchy#overview"));
            QCOMPARE(b.upstreamSection(), QString("skills"));
            QCOMPARE(b.selectedUpstreamId(), QString("skill:omarchy/SKILL.md"));
        }
    }

    void round19ConvergenceAndSecurity() {
        // 1. F103 + F99 + F104: Repeated filtered saves never overwrite sibling entry; empty revision tokens rejected;
        // dirty-editor delete uses editor's original revision tokens rather than refreshed selectedLocal.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r19_f103_reg.db";
            const QString up = env.path() + "/r19_f103_up.db";
            const QString loc = env.path() + "/r19_f103_loc/local.db";
            createSyntheticUpstreamDb(up, "p103", "Pack 103", "slug-103", "Problem 103");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p103", "Pack 103", "", up, loc, "", "", "", ""));
            b.selectPack("p103");
            QCOMPARE(b.saveLocalEntry("a-ov", "override", "Alpha Title", "Alpha Sum", "Alpha Body", "override", "", "", "", true), QString("a-ov"));
            QCOMPARE(b.saveLocalEntry("b-ov", "override", "Beta Title", "Beta Sum", "Beta Body", "override", "", "", "", true), QString("b-ov"));

            Theme theme(env.path() + "/missing-theme", nullptr, env.path() + "/missing-hyprctl");
            Translator translator("en");
            QQmlApplicationEngine engine;
            engine.rootContext()->setContextProperty("translator", &translator);
            engine.rootContext()->setContextProperty("theme", &theme);
            engine.rootContext()->setContextProperty("backend", &b);
            engine.rootContext()->setContextProperty("initialTab", QString("local"));
            engine.load(QUrl("qrc:/Main.qml"));
            QVERIFY(!engine.rootObjects().isEmpty());
            auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
            QVERIFY(window);
            QVERIFY(QTest::qWaitForWindowExposed(window));

            // F103: Filter to "override", select a-ov, change kind to "device", click Save TWICE without further edits.
            b.setLocalKindFilter("override");
            b.selectLocal("a-ov");
            QMetaObject::invokeMethod(window, "loadLocalEditorFromSelection");
            window->setProperty("editKind", QString("device"));
            auto *saveBtn = item(window->contentItem(), "saveLocalBtn");
            QVERIFY(saveBtn);
            QMetaObject::invokeMethod(saveBtn, "clicked");
            QCOMPARE(b.selectedLocalId(), QString("b-ov"));
            QCOMPARE(window->property("editOriginalId").toString(), QString("a-ov"));
            QCOMPARE(window->property("editTitle").toString(), QString("Alpha Title"));
            QCOMPARE(window->property("editBody").toString(), QString("Alpha Body"));

            QMetaObject::invokeMethod(saveBtn, "clicked");
            QCOMPARE(b.lastError(), QString());
            QCOMPARE(window->property("editOriginalId").toString(), QString("a-ov"));
            QCOMPARE(window->property("editTitle").toString(), QString("Alpha Title"));
            QCOMPARE(window->property("editBody").toString(), QString("Alpha Body"));
            QCOMPARE(b.lastSavedLocalRevision().value("kind").toString(), QString("device"));
            QCOMPARE(b.lastSavedLocalRevision().value("title").toString(), QString("Alpha Title"));

            b.setLocalKindFilter("all");
            b.selectLocal("a-ov");
            QCOMPARE(b.selectedLocal().value("title").toString(), QString("Alpha Title"));
            QCOMPARE(b.selectedLocal().value("body").toString(), QString("Alpha Body"));
            b.selectLocal("b-ov");
            QCOMPARE(b.selectedLocal().value("title").toString(), QString("Beta Title"));
            QCOMPARE(b.selectedLocal().value("body").toString(), QString("Beta Body"));

            // F99: Existing-entry save via saveLocalEntryForPack without revision tokens is rejected.
            QVERIFY(b.saveLocalEntryForPack("p103", up, loc, "a-ov", "device", "No Tokens", "S", "Body",
                                            "device", "", "", "", false, false, "").isEmpty());
            QVERIFY(b.lastError().contains("Missing editor revision tokens"));

            // F104: Dirty edit on b-ov -> external DB update -> search refreshes selectedLocal -> Delete still uses
            // editor's original revision tokens and fails closed on unseen revision.
            b.selectLocal("b-ov");
            QMetaObject::invokeMethod(window, "loadLocalEditorFromSelection");
            window->setProperty("editTitle", QString("Dirty Beta Local"));
            window->setProperty("editDirty", true);
            {
                const QString cname = "ext_f104_update";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE local_entries SET title = 'Unseen External Beta', updated_at = '2026-12-16T23:59:58Z' WHERE id = 'b-ov'"));
                    QVERIFY(q.exec("UPDATE local_fts SET title = 'Unseen External Beta' WHERE entry_id = 'b-ov'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            b.setLocalSearch("Unseen");
            QCOMPARE(b.selectedLocalId(), QString("b-ov"));
            QCOMPARE(b.selectedLocal().value("title").toString(), QString("Unseen External Beta"));
            auto *delBtn = item(window->contentItem(), "deleteLocalBtn");
            auto *delDlg = window->findChild<QObject *>("deleteConfirmDialog");
            QVERIFY(delBtn);
            QVERIFY(delDlg);
            QMetaObject::invokeMethod(delBtn, "clicked");
            QTRY_VERIFY(delDlg->property("opened").toBool());
            QMetaObject::invokeMethod(delDlg, "accept");
            QTRY_VERIFY(!delDlg->property("visible").toBool());
            QVERIFY(b.lastError().contains("changed since delete confirmation opened"));
            b.setLocalSearch("");
            b.selectLocal("b-ov");
            QCOMPARE(b.selectedLocal().value("title").toString(), QString("Unseen External Beta"));
        }

        // 2. F102: Dirty Archive flushing deferred registry reload to replacement DB must NOT mutate replacement DB.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r19_f102_reg.db";
            const QString packRoot = env.path() + "/packs/r19-a";
            QString upA, cliA;
            createPackRootWithCli(packRoot, "pack-r102", "Pack 102", "pack-r102", "cli-r102", "#!/bin/sh\nsleep 0.25\necho OK\n", &upA, &cliA);
            const QString locA1 = env.path() + "/loc102_a1/local.db";
            const QString locA2 = env.path() + "/loc102_a2/local.db";
            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("pack-r102", "Pack 102", "", upA, locA1, cliA, "", "", "", packRoot));
            b.selectPack("pack-r102");
            QCOMPARE(b.saveLocalEntry("gpu", "device", "Orig GPU", "S", "Body 1", "device", "", "", "", true, false), QString("gpu"));

            // Seed replacement locA2 with matching 'gpu' ID.
            {
                const QString sharedUp = env.path() + "/r19_shared_up.db";
                createSyntheticUpstreamDb(sharedUp, "", "Generic", "g-1", "G1");
                QVERIFY(QDir().mkpath(env.path() + "/loc102_a2"));
                Backend seed2(env.path() + "/r19_seed2_reg.db", nullptr, false);
                QVERIFY(seed2.addPack("s2", "S2", "", sharedUp, locA2, "", "", ""));
                seed2.selectPack("s2");
                QCOMPARE(seed2.saveLocalEntry("gpu", "device", "Replacement GPU", "S", "Wrong target", "device", "", "", "", true, false), QString("gpu"));
            }

            Theme theme(env.path() + "/missing-theme", nullptr, env.path() + "/missing-hyprctl");
            Translator translator("en");
            QQmlApplicationEngine engine;
            engine.rootContext()->setContextProperty("translator", &translator);
            engine.rootContext()->setContextProperty("theme", &theme);
            engine.rootContext()->setContextProperty("backend", &b);
            engine.rootContext()->setContextProperty("initialTab", QString("local"));
            engine.load(QUrl("qrc:/Main.qml"));
            QVERIFY(!engine.rootObjects().isEmpty());
            auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
            QVERIFY(window);
            QVERIFY(QTest::qWaitForWindowExposed(window));

            window->setProperty("editTitle", QString("Dirty Before Swap"));
            window->setProperty("editDirty", true);
            b.runDiscoverSave();
            QVERIFY(b.busy());
            {
                const QString cname = "swap_reg_f102";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare("UPDATE packs SET local_db = ? WHERE id = 'pack-r102'");
                    q.addBindValue(locA2);
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.activeLocalDb(), locA1);

            auto *archBtn = item(window->contentItem(), "archiveLocalBtn");
            auto *discardDlg = window->findChild<QObject *>("confirmDiscardDialog");
            QVERIFY(archBtn);
            QVERIFY(discardDlg);
            QMetaObject::invokeMethod(archBtn, "clicked");
            QTRY_VERIFY(discardDlg->property("opened").toBool());
            auto *discardBtn = window->findChild<QObject *>("discardDiscardBtn");
            QVERIFY(discardBtn);
            QMetaObject::invokeMethod(discardBtn, "clicked");
            QTRY_VERIFY(!discardDlg->property("visible").toBool());
            QTRY_COMPARE(b.activeLocalDb(), locA2);
            QVERIFY(!b.lastError().isEmpty());
            b.selectLocal("gpu");
            QVERIFY(b.selectedLocal().value("active").toBool());
            QCOMPARE(b.selectedLocal().value("title").toString(), QString("Replacement GPU"));
        }

        // 3. F82 + F100: Missing manifest pack_id degrades even when upstream meta is valid; external-alias recovery works with cli_path="";
        // repairing manifest & running runVerifyHash() repopulates sections when upstream transitions back to healthy.
        {
            IsolatedEnvGuard env(false);
            const QString packRoot = env.path() + "/packs/r19-f82";
            QString up, cli;
            createPackRootWithCli(packRoot, "p19r", "Pack 19R", "p19r-sk", "p19r-cli", "#!/bin/sh\necho VERIFIED\n", &up, &cli);
            const QString reg = env.path() + "/r19_f82_reg.db";
            const QString loc = env.path() + "/r19_f82_loc/local.db";
            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p19r", "Pack 19R", "", up, loc, cli, "", "", "", packRoot));
            QVERIFY(b.upstreamHealthy());
            QVERIFY(b.hasProblems());
            QVERIFY(b.hasSkills());

            // F82: Manifest without effective pack_id degrades cleanly; F100 clearing sections recovers on runVerifyHash().
            QVERIFY(write(packRoot + "/.skillpack-manifest.json", "{\"schema_version\":1}\n"));
            b.refreshAll();
            QVERIFY(!b.upstreamHealthy());
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            QVERIFY(!b.hasProblems());
            QVERIFY(!b.hasSkills());

            QVERIFY(write(packRoot + "/.skillpack-manifest.json", "{\"pack_id\":\"p19r\"}\n"));
            b.runVerifyHash();
            QTRY_VERIFY(!b.busy());
            QVERIFY(b.upstreamHealthy());
            QVERIFY(b.hasProblems());
            QVERIFY(b.hasSkills());
            QVERIFY(!b.upstreamItems().isEmpty());

            // F82 external-alias recovery with cli_path = "" and pack_root = "":
            const QString extUp = env.path() + "/ext19/upstream.db";
            QVERIFY(QDir().mkpath(env.path() + "/ext19"));
            createSyntheticUpstreamDb(extUp, "p19ext", "Pack 19 Ext", "s19e", "Title 19E");
            const QString packRootExt = env.path() + "/packs/r19-ext-alias";
            const QString skExt = packRootExt + "/sk19e";
            QVERIFY(QDir().mkpath(skExt + "/data"));
            QVERIFY(write(packRootExt + "/.skillpack-manifest.json", "{\"schema_version\":1}\n"));
            QVERIFY(QFile::link(extUp, skExt + "/data/upstream.db"));
            const QString skillsDir = env.home() + "/.agents/skills";
            QVERIFY(QDir().mkpath(skillsDir));
            const QString aliasLink = skillsDir + "/sk19e";
            QVERIFY(QFile::link(skExt, aliasLink));
            const QString regExt = env.path() + "/r19_ext_reg.db";
            Backend bExt(regExt, nullptr, false);
            QVERIFY(bExt.addPack("p19ext", "Pack 19 Ext", "", extUp, env.path() + "/r19_ext_loc/local.db", "", "", "", ""));
            QCOMPARE(bExt.packStatus().value("packRoot").toString(), QFileInfo(packRootExt).canonicalFilePath());
            QVERIFY(!bExt.upstreamHealthy());
            QCOMPARE(bExt.packStatus().value("health").toString(), QString("degraded"));
            QVERIFY(QFile::remove(aliasLink));
            QVERIFY(QDir(packRootExt).removeRecursively());
        }

        // 4. F97 + F105: Env candidate with unsafe local dir must not reserve seenPaths over clean installed skill;
        // missing local.db with symlinked local.db-wal sidecar degrades localIntegrityOk and health.
        {
            IsolatedEnvGuard env(false);
            const QString skillsDir = env.home() + "/.agents/skills";
            const QString skUp = skillsDir + "/r19-f97/data/upstream.db";
            QVERIFY(QDir().mkpath(skillsDir + "/r19-f97/data"));
            createSyntheticUpstreamDb(skUp, "p97r19", "Installed 97R19", "s97", "Title 97");

            const QString badLocalDir = env.path() + "/unsafe_env_loc";
            QVERIFY(QDir().mkpath(badLocalDir));
            const QString trapTarget = env.path() + "/trap_wal.bin";
            QVERIFY(write(trapTarget, "trap"));
            QVERIFY(QFile::link(trapTarget, badLocalDir + "/local.db-wal"));

            qputenv("OPINIONATED_UPSTREAM_DB", skUp.toUtf8());
            qputenv("OPINIONATED_LOCAL_DIR", badLocalDir.toUtf8());
            Backend b(env.path() + "/r19_f97_reg.db", nullptr, true);
            QCOMPARE(b.packs().size(), 1);
            QCOMPARE(b.packs().first().toMap().value("id").toString(), QString("p97r19"));
            QVERIFY(b.activeLocalDb() != (badLocalDir + "/local.db"));
            QCOMPARE(b.packStatus().value("health").toString(), QString("healthy"));

            // F105: Registered pack with missing local.db and symlinked local.db-wal must report localIntegrityOk=false & degraded.
            qunsetenv("OPINIONATED_UPSTREAM_DB");
            qunsetenv("OPINIONATED_LOCAL_DIR");
            const QString loc105Dir = env.path() + "/f105_loc";
            QVERIFY(QDir().mkpath(loc105Dir));
            QVERIFY(QFile::link(trapTarget, loc105Dir + "/local.db-wal"));
            Backend b105(env.path() + "/r19_f105_reg.db", nullptr, false);
            QVERIFY(!b105.addPack("p105", "Pack 105", "", skUp, loc105Dir + "/local.db", "", "", "", ""));
            {
                const QString cname = "seed_f105_reg";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(env.path() + "/r19_f105_reg.db");
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare("INSERT INTO packs(id, name, description, upstream_db, local_db, cli_path, pack_root, repo_dir, upstream_repo, expected_routers, updated_at) "
                              "VALUES ('p105', 'Pack 105', '', ?, ?, '', '', '', '', '', '2026-12-16T00:00:00Z')");
                    q.addBindValue(skUp);
                    q.addBindValue(loc105Dir + "/local.db");
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            b105.refreshAll();
            b105.selectPack("p105");
            QVERIFY(!b105.packStatus().value("localIntegrityOk").toBool());
            QCOMPARE(b105.packStatus().value("health").toString(), QString("degraded"));
        }
    }

    void round20ConvergenceAndSecurity() {
        // 1. F102 (Discard after external edit) + F108 (Dirty delete clears editor) + F107 (Save flushing deferred reload refreshes editor).
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r20_reg.db";
            const QString packRoot = env.path() + "/packs/r20-a";
            QString upA, cliA;
            createPackRootWithCli(packRoot, "pack-r20", "Pack 20", "pack-r20", "cli-r20", "#!/bin/sh\nsleep 0.25\necho OK\n", &upA, &cliA);
            const QString locA1 = env.path() + "/loc20_a1/local.db";
            const QString locA2 = env.path() + "/loc20_a2/local.db";
            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("pack-r20", "Pack 20", "", upA, locA1, cliA, "", "", "", packRoot));
            b.selectPack("pack-r20");
            QCOMPARE(b.saveLocalEntry("e-arch", "override", "Orig Arch", "S", "Body Arch", "override", "", "", "", true, false), QString("e-arch"));
            QCOMPARE(b.saveLocalEntry("e-del", "device", "Orig Del", "S", "Body Del", "device", "", "", "", true, false), QString("e-del"));
            QCOMPARE(b.saveLocalEntry("gpu", "device", "Orig GPU", "S", "Body GPU", "device", "", "", "", true, false), QString("gpu"));

            // Seed replacement locA2 with a distinct 'gpu' revision.
            {
                const QString sharedUp = env.path() + "/r20_shared_up.db";
                createSyntheticUpstreamDb(sharedUp, "", "Generic", "g-1", "G1");
                QVERIFY(QDir().mkpath(env.path() + "/loc20_a2"));
                Backend seed2(env.path() + "/r20_seed2_reg.db", nullptr, false);
                QVERIFY(seed2.addPack("s2", "S2", "", sharedUp, locA2, "", "", ""));
                seed2.selectPack("s2");
                QCOMPARE(seed2.saveLocalEntry("gpu", "device", "Replacement GPU 20", "S", "Body R20", "device", "", "", "", true, false), QString("gpu"));
            }

            Theme theme(env.path() + "/missing-theme", nullptr, env.path() + "/missing-hyprctl");
            Translator translator("en");
            QQmlApplicationEngine engine;
            engine.rootContext()->setContextProperty("translator", &translator);
            engine.rootContext()->setContextProperty("theme", &theme);
            engine.rootContext()->setContextProperty("backend", &b);
            engine.rootContext()->setContextProperty("initialTab", QString("local"));
            engine.load(QUrl("qrc:/Main.qml"));
            QVERIFY(!engine.rootObjects().isEmpty());
            auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
            QVERIFY(window);
            QVERIFY(QTest::qWaitForWindowExposed(window));

            // F102: External edit + search refresh on e-arch, then Archive -> Discard uses captured revision and rejects archiving unseen revision.
            b.selectLocal("e-arch");
            QMetaObject::invokeMethod(window, "loadLocalEditorFromSelection");
            window->setProperty("editTitle", QString("Dirty Local Arch"));
            window->setProperty("editDirty", true);
            {
                const QString cname = "ext_f102_arch_r20";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(locA1);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE local_entries SET title = 'Unseen Arch Rev', updated_at = '2026-12-16T23:59:59Z' WHERE id = 'e-arch'"));
                    QVERIFY(q.exec("UPDATE local_fts SET title = 'Unseen Arch Rev' WHERE entry_id = 'e-arch'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            b.setLocalSearch("Unseen Arch Rev");
            QCOMPARE(b.selectedLocalId(), QString("e-arch"));
            QCOMPARE(b.selectedLocal().value("title").toString(), QString("Unseen Arch Rev"));
            auto *archBtn = item(window->contentItem(), "archiveLocalBtn");
            auto *discardDlg = window->findChild<QObject *>("confirmDiscardDialog");
            auto *discardBtn = window->findChild<QObject *>("discardDiscardBtn");
            QVERIFY(archBtn && discardDlg && discardBtn);
            QMetaObject::invokeMethod(archBtn, "clicked");
            QTRY_VERIFY(discardDlg->property("opened").toBool());
            QMetaObject::invokeMethod(discardBtn, "clicked");
            QTRY_VERIFY(!discardDlg->property("visible").toBool());
            QVERIFY(b.lastError().contains("changed") || b.lastError().contains("Concurrent"));
            b.setLocalSearch("");
            b.selectLocal("e-arch");
            QVERIFY(b.selectedLocal().value("active").toBool());

            // F108: Dirty edit on unchanged e-del -> Delete accepted -> clears dirty state and reloads next selection.
            b.selectLocal("e-del");
            QMetaObject::invokeMethod(window, "loadLocalEditorFromSelection");
            window->setProperty("editTitle", QString("Unsaved Deleted Draft"));
            window->setProperty("editDirty", true);
            auto *delBtn = item(window->contentItem(), "deleteLocalBtn");
            auto *delDlg = window->findChild<QObject *>("deleteConfirmDialog");
            QVERIFY(delBtn && delDlg);
            QMetaObject::invokeMethod(delBtn, "clicked");
            QTRY_VERIFY(delDlg->property("opened").toBool());
            QMetaObject::invokeMethod(delDlg, "accept");
            QTRY_VERIFY(!delDlg->property("visible").toBool());
            QCOMPARE(window->property("editDirty").toBool(), false);
            QVERIFY(window->property("editOriginalId").toString() != QString("e-del"));

            // F107: Save flushing deferred registry reload to locA2 refreshes editor after savingLocal clears.
            b.selectLocal("gpu");
            QMetaObject::invokeMethod(window, "loadLocalEditorFromSelection");
            window->setProperty("editTitle", QString("Saved Before Reload"));
            window->setProperty("editDirty", true);
            b.runDiscoverSave();
            QVERIFY(b.busy());
            {
                const QString cname = "swap_reg_f107_r20";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare("UPDATE packs SET local_db = ? WHERE id = 'pack-r20'");
                    q.addBindValue(locA2);
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.activeLocalDb(), locA1);
            QVariant saveRet;
            QVERIFY(QMetaObject::invokeMethod(window, "saveCurrentLocal", Q_RETURN_ARG(QVariant, saveRet)));
            QVERIFY(saveRet.toBool());
            QTRY_COMPARE(b.activeLocalDb(), locA2);
            QCOMPARE(window->property("editLocalDb").toString(), locA2);
            QCOMPARE(window->property("editTitle").toString(), QString("Replacement GPU 20"));
            QCOMPARE(window->property("editBody").toString(), QString("Body R20"));
            QCOMPARE(window->property("editDirty").toBool(), false);
        }

        // 2. F106: Pack A with missing upstream.db and Pack B's valid CLI + manifest must reject running B's CLI against A.
        {
            IsolatedEnvGuard env(false);
            const QString packRootB = env.path() + "/packs/r20-b";
            const QString ranMarker = env.path() + "/cli_b_ran.txt";
            QString upB, cliB;
            createPackRootWithCli(
                packRootB, "pack-b", "Pack B", "pack-b", "cli-b",
                QString("#!/bin/sh\necho RAN > \"%1\"\n").arg(ranMarker).toUtf8(),
                &upB, &cliB);
            const QString missingUpA = env.path() + "/pack_a/missing_upstream.db";
            QVERIFY(QDir().mkpath(env.path() + "/pack_a"));
            const QString locA = env.path() + "/loc_a_f106/local.db";
            const QString reg = env.path() + "/r20_f106_reg.db";

            {
                Backend bSeed(reg, nullptr, false);
                QVERIFY(!bSeed.addPack("pack-a", "Pack A", "", missingUpA, locA, cliB, "", "", "", ""));
                QVERIFY(bSeed.lastError().contains("does not match registered pack_id"));
                QVERIFY(!QFileInfo::exists(ranMarker));
                QVERIFY(bSeed.addPack("pack-a", "Pack A", "", missingUpA, locA, "", "", "", "", ""));
            }
            QVERIFY(setPackColumnForTest(reg, "pack-a", "cli_path", cliB));
            Backend b(reg, nullptr, false);
            b.selectPack("pack-a");
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            QVERIFY(b.packStatus().value("packRoot").toString().isEmpty());
            b.runDiscoverSave();
            QVERIFY(!b.busy());
            QVERIFY(b.lastError().contains("does not match registered pack_id"));
            QVERIFY(!QFileInfo::exists(ranMarker));
        }

        // 3. F109: External replacement of local.db makes runVerifyHash() fail closed (degraded, no stale counts with localIntegrityOk=true).
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r20_f109_reg.db";
            const QString up = env.path() + "/r20_f109_up.db";
            const QString locDir = env.path() + "/r20_f109_loc";
            const QString loc = locDir + "/local.db";
            createSyntheticUpstreamDb(up, "p109", "Pack 109", "s109", "Title 109");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p109", "Pack 109", "", up, loc, "", "", "", ""));
            b.selectPack("p109");
            QCOMPARE(b.saveLocalEntry("e1", "override", "T1", "S", "B1", "override", "", "", "", true, false), QString("e1"));
            QCOMPARE(b.saveLocalEntry("e2", "device", "T2", "S", "B2", "device", "", "", "", true, false), QString("e2"));
            b.runVerifyHash();
            QCOMPARE(b.packStatus().value("localIntegrityOk").toBool(), true);
            QCOMPARE(b.packStatus().value("localActiveTotal").toInt(), 2);

            const QString tmpLoc = locDir + "/replacement_local.db";
            {
                const QString cname = "seed_repl_f109";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(tmpLoc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"));
                    QVERIFY(q.exec("CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, source_slug TEXT NOT NULL DEFAULT '', relation TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QVERIFY(std::rename(QFile::encodeName(tmpLoc).constData(), QFile::encodeName(loc).constData()) == 0);

            b.runVerifyHash();
            QCOMPARE(b.packStatus().value("localIntegrityOk").toBool(), false);
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            QCOMPARE(b.packStatus().value("localActiveTotal").toInt(), 0);
        }
    }

    void round21ConvergenceAndSecurity() {
        // 1. F110 + F108: Deleting or creating an entry clears CLI auto_allocated_ids provenance;
        // lastDeleteCommitted() tracks committed delete even if a post-commit check warns.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r21_f110_reg.db";
            const QString up = env.path() + "/r21_f110_up.db";
            const QString loc = env.path() + "/r21_f110_loc/local.db";
            createSyntheticUpstreamDb(up, "p110", "Pack 110", "s110", "Title 110");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p110", "Pack 110", "", up, loc, "", "", "", ""));
            b.selectPack("p110");
            QCOMPARE(b.saveLocalEntry("device-c-2", "device", "C#", "S", "Body C#", "device", "", "", "", true, false), QString("device-c-2"));
            {
                const QString cname = "seed_r21_autoids";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO local_meta(key, value) VALUES ('auto_allocated_ids', '[\"device-c-2\",\"other-auto-2\"]')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            const QString dbId = b.activeLocalDbIdentity();
            const QString updAt = b.selectedLocal().value("updatedAt").toString();
            const QString dig = b.selectedLocal().value("revisionDigest").toString();
            QVERIFY(b.deleteLocalEntryForPackVerified("p110", up, loc, dbId, updAt, dig, "device-c-2"));
            QVERIFY(b.lastDeleteCommitted());
            {
                const QString cname = "chk_r21_autoids";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT value FROM local_meta WHERE key = 'auto_allocated_ids'"));
                    QVERIFY(q.next());
                    QCOMPARE(q.value(0).toString(), QString("[\"other-auto-2\"]"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            // Explicit create of other-auto-2 clears any residual auto marker.
            {
                const QString cname = "seed_r21_stale_auto";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO local_meta(key, value) VALUES ('auto_allocated_ids', '[\"device-c-2\",\"other-auto-2\"]')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QCOMPARE(b.saveLocalEntry("other-auto-2", "device", "Other", "S", "Body", "device", "", "", "", true, false), QString("other-auto-2"));
            {
                const QString cname = "chk_r21_autoids2";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT value FROM local_meta WHERE key = 'auto_allocated_ids'"));
                    QVERIFY(q.next());
                    QCOMPARE(q.value(0).toString(), QString("[\"device-c-2\"]"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
        }

        // 2. F112 (Cancel pack switch keeps binding) + F111 (Removing last registration during maintenance clears lists/editor).
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r21_qml_reg.db";
            const QString packRoot1 = env.path() + "/packs/r21-p1";
            QString up1, cli1;
            createPackRootWithCli(packRoot1, "aaa-p1", "Alpha Pack", "aaa-p1", "cli-p1", "#!/bin/sh\nsleep 0.25\necho OK\n", &up1, &cli1);
            const QString up2 = env.path() + "/r21_p2_up.db";
            createSyntheticUpstreamDb(up2, "zzz-p2", "Zulu Pack", "s2", "Title 2");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("aaa-p1", "Alpha Pack", "", up1, env.path() + "/loc1/local.db", cli1, "", "", "", packRoot1));
            QVERIFY(b.addPack("zzz-p2", "Zulu Pack", "", up2, env.path() + "/loc2/local.db", "", "", "", ""));
            QVERIFY(b.selectPack("aaa-p1"));
            QCOMPARE(b.saveLocalEntry("e1", "override", "Title E1", "S", "Body E1", "override", "", "", "", true, false), QString("e1"));

            Theme theme(env.path() + "/missing-theme", nullptr, env.path() + "/missing-hyprctl");
            Translator translator("en");
            QQmlApplicationEngine engine;
            engine.rootContext()->setContextProperty("translator", &translator);
            engine.rootContext()->setContextProperty("theme", &theme);
            engine.rootContext()->setContextProperty("backend", &b);
            engine.rootContext()->setContextProperty("initialTab", QString("local"));
            engine.load(QUrl("qrc:/Main.qml"));
            QVERIFY(!engine.rootObjects().isEmpty());
            auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
            QVERIFY(window);
            QVERIFY(QTest::qWaitForWindowExposed(window));

            auto *packSel = window->findChild<QObject *>("packSelector");
            auto *discardDlg = window->findChild<QObject *>("confirmDiscardDialog");
            auto *cancelBtn = window->findChild<QObject *>("discardCancelBtn");
            QVERIFY(packSel && discardDlg && cancelBtn);
            QCOMPARE(packSel->property("currentIndex").toInt(), 0);

            // Dirty editor, trigger switch via packSelector to index 1, then Cancel.
            window->setProperty("editTitle", QString("Unsaved Edit"));
            window->setProperty("editDirty", true);
            QMetaObject::invokeMethod(packSel, "activated", Q_ARG(int, 1));
            QTRY_VERIFY(discardDlg->property("opened").toBool());
            QMetaObject::invokeMethod(cancelBtn, "clicked");
            QTRY_VERIFY(!discardDlg->property("visible").toBool());
            QCOMPARE(b.activePackId(), QString("aaa-p1"));
            QCOMPARE(packSel->property("currentIndex").toInt(), 0);

            // Declarative binding must remain intact when Maintenance (backend.selectPack) switches to zzz-p2!
            window->setProperty("editDirty", false);
            QVERIFY(b.selectPack("zzz-p2"));
            QTRY_COMPARE(packSel->property("currentIndex").toInt(), 1);
            QVERIFY(b.selectPack("aaa-p1"));
            QTRY_COMPARE(packSel->property("currentIndex").toInt(), 0);

            // F111: Clean editor, start maintenance on aaa-p1, delete ALL registrations externally -> lists/selections clear.
            window->setProperty("editDirty", false);
            b.selectLocal("e1");
            QMetaObject::invokeMethod(window, "loadLocalEditorFromSelection");
            b.runDiscoverSave();
            QVERIFY(b.busy());
            {
                const QString cname = "drop_all_packs_r21";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DELETE FROM packs"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.activePackId(), QString());
            QVERIFY(b.upstreamItems().isEmpty());
            QVERIFY(b.localItems().isEmpty());
            QVERIFY(b.selectedLocal().isEmpty());
            QVERIFY(window->property("editTitle").toString().isEmpty());
        }

        // 3. F113: Unavailable explicit pack fails closed in Backend constructor, selectPack(), and opinionated --pack binary.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r21_f113_reg.db";
            const QString up = env.path() + "/r21_f113_up.db";
            createSyntheticUpstreamDb(up, "real-pack", "Real Pack", "s113", "Title 113");
            {
                Backend seed(reg, nullptr, false);
                QVERIFY(seed.addPack("real-pack", "Real Pack", "", up, env.path() + "/r21_f113_loc/local.db", "", "", "", ""));
            }

            Backend explicitMissing(reg, nullptr, false, "missing-id");
            QCOMPARE(explicitMissing.activePackId(), QString());
            QVERIFY(explicitMissing.lastError().contains("missing-id"));
            QVERIFY(!explicitMissing.selectPack("missing-id"));
            QCOMPARE(explicitMissing.activePackId(), QString());

            const QString binPath = QCoreApplication::applicationDirPath() + "/opinionated";
            QVERIFY(QFileInfo::exists(binPath));
            QProcess proc;
            QProcessEnvironment penv = QProcessEnvironment::systemEnvironment();
            penv.insert("HOME", env.home());
            penv.insert("XDG_DATA_HOME", env.path() + "/xdg_data");
            penv.insert("XDG_STATE_HOME", env.path() + "/xdg_state");
            penv.insert("OPINIONATED_REGISTRY_DB", reg);
            penv.insert("OPINIONATED_PREFS_DB", env.path() + "/prefs_f113.db");
            penv.insert("OPINIONATED_DISABLE_AUTODISCOVER", "1");
            penv.insert("QT_QPA_PLATFORM", "offscreen");
            proc.setProcessEnvironment(penv);
            proc.start(binPath, {"--pack", "missing-id"});
            QVERIFY(proc.waitForFinished(10000));
            QCOMPARE(proc.exitCode(), 1);
            QVERIFY(QString::fromUtf8(proc.readAllStandardError()).contains("missing-id"));
        }
    }

    void round22ConvergenceAndSecurity() {
        // 1. F114 (New draft against replaced existing local.db fails closed) + F111 (Switch pack during maintenance + remove active B).
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r22_reg.db";
            const QString packRootA = env.path() + "/packs/r22-a";
            const QString packRootB = env.path() + "/packs/r22-b";
            QString upA, cliA, upB, cliB;
            createPackRootWithCli(packRootA, "aaa-r22", "Alpha 22", "aaa-r22", "cli-a22", "#!/bin/sh\nsleep 0.25\necho OKA\n", &upA, &cliA);
            createPackRootWithCli(packRootB, "bbb-r22", "Beta 22", "bbb-r22", "cli-b22", "#!/bin/sh\necho OKB\n", &upB, &cliB);
            const QString locA = env.path() + "/r22_loc_a/local.db";
            const QString locB = env.path() + "/r22_loc_b/local.db";

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("aaa-r22", "Alpha 22", "", upA, locA, cliA, "", "", "", packRootA));
            QVERIFY(b.addPack("bbb-r22", "Beta 22", "", upB, locB, cliB, "", "", "", packRootB));
            QVERIFY(b.selectPack("aaa-r22"));
            QCOMPARE(b.saveLocalEntry("seed-a", "override", "Seed A", "S", "Body A", "override", "", "", "", true, false), QString("seed-a"));

            Theme theme(env.path() + "/missing-theme", nullptr, env.path() + "/missing-hyprctl");
            Translator translator("en");
            QQmlApplicationEngine engine;
            engine.rootContext()->setContextProperty("translator", &translator);
            engine.rootContext()->setContextProperty("theme", &theme);
            engine.rootContext()->setContextProperty("backend", &b);
            engine.rootContext()->setContextProperty("initialTab", QString("local"));
            engine.load(QUrl("qrc:/Main.qml"));
            QVERIFY(!engine.rootObjects().isEmpty());
            auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
            QVERIFY(window);
            QVERIFY(QTest::qWaitForWindowExposed(window));

            // F114: Start maintenance, start new dirty draft, replace locA with tmpLoc, wait for maintenance -> save MUST fail closed.
            b.runDiscoverSave();
            QVERIFY(b.busy());
            QMetaObject::invokeMethod(window, "startNewLocalEntry", Q_ARG(QVariant, QVariant()), Q_ARG(QVariant, -1));
            window->setProperty("editId", QString("new-draft-f114"));
            window->setProperty("localIdExplicit", true);
            window->setProperty("editTitle", QString("New Draft F114"));
            window->setProperty("editBody", QString("Body F114"));
            window->setProperty("editDirty", true);

            const QString replLoc = env.path() + "/repl_f114.db";
            {
                const QString cname = "seed_repl_f114";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(replLoc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"));
                    QVERIFY(q.exec("INSERT INTO local_meta VALUES ('schema_version', '2')"));
                    QVERIFY(q.exec("INSERT INTO local_meta VALUES ('storage_mode', 'sqlite')"));
                    QVERIFY(q.exec("CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override','device','env','logbook')), title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, source_slug TEXT NOT NULL DEFAULT '', relation TEXT NOT NULL DEFAULT '' CHECK (relation IN ('','override','clone','note')), created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)"));
                    QVERIFY(q.exec("CREATE VIRTUAL TABLE local_fts USING fts5(title, summary, supersedes, tags, body, entry_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\")"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QVERIFY(std::rename(QFile::encodeName(replLoc).constData(), QFile::encodeName(locA).constData()) == 0);
            QTRY_VERIFY(!b.busy());

            QVariant saveRet;
            QVERIFY(QMetaObject::invokeMethod(window, "saveCurrentLocal", Q_RETURN_ARG(QVariant, saveRet)));
            QVERIFY(!saveRet.toBool());
            QVERIFY(b.lastError().contains("replaced") || b.lastError().contains("no longer matches") || b.lastError().contains("identity"));
            {
                const QString cname = "chk_repl_f114_clean";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(locA);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT count(*) FROM local_entries WHERE id = 'new-draft-f114'"));
                    QVERIFY(q.next());
                    QCOMPARE(q.value(0).toInt(), 0);
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            window->setProperty("editDirty", false);

            // F111: Start maintenance on A, switch to B cleanly, externally delete B from registry.db -> completion falls back to A.
            QVERIFY(b.selectPack("aaa-r22"));
            b.runDiscoverSave();
            QVERIFY(b.busy());
            QVERIFY(b.selectPack("bbb-r22"));
            QCOMPARE(b.activePackId(), QString("bbb-r22"));
            {
                const QString cname = "drop_b_f111";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DELETE FROM packs WHERE id = 'bbb-r22'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.activePackId(), QString("aaa-r22"));
            auto *packSel = window->findChild<QObject *>("packSelector");
            QVERIFY(packSel);
            QCOMPARE(packSel->property("currentIndex").toInt(), 0);
        }

        // 2. F113: Empty registry with autoDiscover=true and explicit --pack missing-id registers without opening/migrating local.db.
        {
            IsolatedEnvGuard env(false);
            qunsetenv("OPINIONATED_DISABLE_AUTODISCOVER");
            const QString reg = env.path() + "/r22_f113_autodisc.db";
            const QString up = env.path() + "/r22_f113_up.db";
            const QString locDir = env.path() + "/r22_f113_loc";
            const QString loc = locDir + "/local.db";
            createSyntheticUpstreamDb(up, "disc-pack", "Disc Pack", "s-d", "Title D");
            QVERIFY(QDir().mkpath(locDir));
            {
                const QString cname = "seed_legacy_no_open_f113";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)"));
                    QVERIFY(q.exec("INSERT INTO local_entries VALUES ('e-leg', 'override', 'Legacy', 'S', 'Body', 'override', '', '2026-12-16T00:00:00Z', '2026-12-16T00:00:00Z', 1)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            qputenv("OPINIONATED_UPSTREAM_DB", up.toUtf8());
            qputenv("OPINIONATED_LOCAL_DIR", locDir.toUtf8());

            Backend b(reg, nullptr, true, "missing-id");
            QCOMPARE(b.activePackId(), QString());
            QCOMPARE(b.packs().size(), 1);
            QVERIFY(b.lastError().contains("missing-id"));
            {
                const QString cname = "chk_not_migrated_f113";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='local_meta'"));
                    QVERIFY(q.next());
                    QCOMPARE(q.value(0).toInt(), 0);
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            qunsetenv("OPINIONATED_UPSTREAM_DB");
            qunsetenv("OPINIONATED_LOCAL_DIR");
        }

        // 3. F109 (live FTS parity) + F116 (active = 2) + F115 (auto_allocated_ids) + F117 (invalidate cached update on upstream rebuild).
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r22_db_checks_reg.db";
            const QString up = env.path() + "/r22_db_checks_up.db";
            const QString loc = env.path() + "/r22_db_checks_loc/local.db";
            createSyntheticUpstreamDb(up, "p22", "Pack 22", "s22", "Title 22");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p22", "Pack 22", "", up, loc, "", "", "", ""));
            QVERIFY(b.selectPack("p22"));

            // F115: Auto collision allocation records marker; explicit creation does not.
            QCOMPARE(b.saveLocalEntry("", "device", "C++", "S", "B1", "device", "", "", "", true, true), QString("device-c"));
            QCOMPARE(b.saveLocalEntry("", "device", "C#", "S", "B2", "device", "", "", "", true, true), QString("device-c-2"));
            QCOMPARE(b.saveLocalEntry("device-explicit-2", "device", "Explicit", "S", "B3", "device", "", "", "", true, false), QString("device-explicit-2"));
            {
                const QString cname = "chk_f115_markers";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT value FROM local_meta WHERE key = 'auto_allocated_ids'"));
                    QVERIFY(q.next());
                    const QString val = q.value(0).toString();
                    QVERIFY(val.contains("device-c-2"));
                    QVERIFY(!val.contains("device-explicit-2"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            // F117: Cache update state for current upstream gen, externally rebuild upstream.db, verify cache invalidated on runVerifyHash().
            b.runVerifyHash();
            b.m_cachedUpdateByPack.insert("p22", QVariantMap{{"state", "update-available"}, {"remote_head", "b"}});
            b.m_cachedUpstreamGenByPack.insert("p22", b.activeUpstreamGeneration());
            b.runVerifyHash();
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("update-available"));

            const QString rebuiltUp = env.path() + "/rebuilt_up_f117.db";
            createSyntheticUpstreamDb(rebuiltUp, "p22", "Pack 22", "s22-new", "Title 22 Rebuilt");
            QVERIFY(std::rename(QFile::encodeName(rebuiltUp).constData(), QFile::encodeName(up).constData()) == 0);
            b.runVerifyHash();
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));
            QCOMPARE(b.packStatus().value("health").toString(), QString("healthy"));

            // F109: Externally corrupt local_fts content -> runVerifyHash() must report localIntegrityOk=false & degraded.
            {
                const QString cname = "stale_fts_f109";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE local_entries SET body = 'Tampered Body' WHERE id = 'device-c'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            b.runVerifyHash();
            QCOMPARE(b.packStatus().value("localIntegrityOk").toBool(), false);
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));

            // Restore FTS parity, then insert active = 2 -> F116 must reject in both runVerifyHash() and ensureLocalSchema().
            {
                const QString cname = "bad_active_f116";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE local_entries SET body = 'B1' WHERE id = 'device-c'"));
                    QVERIFY(q.exec("UPDATE local_entries SET active = 2 WHERE id = 'device-explicit-2'"));
                    QVERIFY(q.exec("DELETE FROM local_fts WHERE entry_id = 'device-explicit-2'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            b.runVerifyHash();
            QCOMPARE(b.packStatus().value("localIntegrityOk").toBool(), false);
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            QCOMPARE(b.packStatus().value("localActiveTotal").toInt(), 0);
            QVERIFY(b.saveLocalEntry("e-fail", "override", "T", "S", "B", "override", "", "", "", true, false).isEmpty());
        }
    }

    void round23ConvergenceAndSecurity() {
        // 1. F114 + F119: Absent/unverified draft identities fail closed before ensureLocalSchema(),
        // and retrying a rejected save/archive/delete does not open, set WAL on, or migrate a replacement DB.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r23_f114_reg.db";
            const QString up = env.path() + "/r23_f114_up.db";
            const QString loc = env.path() + "/r23_f114_loc/local.db";
            createSyntheticUpstreamDb(up, "p23", "Pack 23", "s23", "Title 23");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p23", "Pack 23", "", up, loc, "", "", "", ""));
            QVERIFY(b.selectPack("p23"));

            // Absent local.db -> draft captures "__ABSENT__"
            QCOMPARE(b.captureLocalDbIdentityForDraft(), QString("__ABSENT__"));
            // Create a legacy DELETE-mode replacement local.db after draft began.
            QVERIFY(QDir().mkpath(env.path() + "/r23_f114_loc"));
            {
                const QString cname = "seed_absent_repl";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("PRAGMA journal_mode = DELETE"));
                    QVERIFY(q.exec("CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)"));
                    QVERIFY(q.exec("INSERT INTO local_entries VALUES ('ext-1', 'override', 'Ext', 'S', 'B', 'override', '', '2026-12-16T00:00:00Z', '2026-12-16T00:00:00Z', 1)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            // Saving with "__ABSENT__" rejects cleanly WITHOUT opening or migrating loc.
            QCOMPARE(b.saveLocalEntryForPack("p23", up, loc, "new-a", "logbook", "T", "S", "Body", "tag", "", "", "", true, false, "", "__ABSENT__", "", "", false), QString());
            QVERIFY(b.lastError().contains("appeared after draft opened"));
            QVERIFY(!QFileInfo::exists(loc + "-wal"));
            {
                const QString cname = "chk_unmigrated_absent";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("PRAGMA journal_mode") && q.next());
                    QCOMPARE(q.value(0).toString().toLower(), QString("delete"));
                    QVERIFY(q.exec("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='local_meta'") && q.next());
                    QCOMPARE(q.value(0).toInt(), 0);
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            // Also "__UNVERIFIED__" rejects immediately before ensureLocalSchema().
            QCOMPARE(b.saveLocalEntryForPack("p23", up, loc, "new-u", "logbook", "T", "S", "Body", "tag", "", "", "", true, false, "", "__UNVERIFIED__", "", "", false), QString());
            QVERIFY(b.lastError().contains("could not be verified"));

            // Now reset with a clean SQLite local.db, save one entry, capture identity/digest, replace with legacy DELETE-mode DB,
            // and verify retry save/archive/delete NEVER migrates the replacement DB (F119).
            QVERIFY(QFile::remove(loc));
            b.selectPack("p23");
            const QString eid = b.saveLocalEntry("e-23", "device", "E23", "S", "Body 23", "device", "", "", "", true, false);
            QVERIFY(!eid.isEmpty());
            b.selectLocal(eid);
            const QString origIdent = b.activeLocalDbIdentity();
            const QString origUpd = b.selectedLocal().value("updatedAt").toString();
            const QString origDig = b.selectedLocal().value("revisionDigest").toString();
            QVERIFY(!origIdent.isEmpty());

            const QString replLegacy = env.path() + "/repl_legacy_f119.db";
            {
                const QString cname = "seed_repl_f119";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(replLegacy);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("PRAGMA journal_mode = DELETE"));
                    QVERIFY(q.exec("CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)"));
                    QVERIFY(q.exec("INSERT INTO local_entries VALUES ('e-23', 'device', 'Replaced', 'S', 'Other', 'device', '', '2026-12-16T00:00:00Z', '2026-12-16T00:00:00Z', 1)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QVERIFY(std::rename(QFile::encodeName(replLegacy).constData(), QFile::encodeName(loc).constData()) == 0);
            QFile::remove(loc + "-wal");
            QFile::remove(loc + "-shm");

            // 1st attempt AND 2nd retry MUST fail before ensureLocalSchema().
            for (int attempt = 0; attempt < 2; ++attempt) {
                QCOMPARE(b.saveLocalEntryForPack("p23", up, loc, eid, "device", "Edit", "S", "NewBody", "device", "", "", "", false, false, "", origIdent, origUpd, origDig, true), QString());
                QVERIFY(!b.setLocalActiveForPack("p23", up, loc, origIdent, eid, false, origUpd, origDig));
                QVERIFY(!b.deleteLocalEntryForPackVerified("p23", up, loc, origIdent, origUpd, origDig, eid));
            }
            QVERIFY(!QFileInfo::exists(loc + "-wal"));
            {
                const QString cname = "chk_repl_untouched_f119";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("PRAGMA journal_mode") && q.next());
                    QCOMPARE(q.value(0).toString().toLower(), QString("delete"));
                    QVERIFY(q.exec("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='local_meta'") && q.next());
                    QCOMPARE(q.value(0).toInt(), 0);
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
        }

        // 2. F111: Malformed JSON output from check-updates still reconciles unregistered active pack B.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r23_f111_reg.db";
            const QString packRootA = env.path() + "/packs/r23-a";
            const QString packRootB = env.path() + "/packs/r23-b";
            QString upA, cliA, upB, cliB;
            createPackRootWithCli(packRootA, "aaa-23", "Alpha 23", "aaa-23", "cli-a23", "#!/bin/sh\nsleep 0.2\nprintf 'not-json'\n", &upA, &cliA);
            createPackRootWithCli(packRootB, "bbb-23", "Beta 23", "bbb-23", "cli-b23", "#!/bin/sh\necho OK\n", &upB, &cliB);
            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("aaa-23", "Alpha 23", "", upA, env.path() + "/l23a/local.db", cliA, "", "", "", packRootA));
            QVERIFY(b.addPack("bbb-23", "Beta 23", "", upB, env.path() + "/l23b/local.db", cliB, "", "", "", packRootB));
            QVERIFY(b.selectPack("aaa-23"));
            b.runCheckUpdates();
            QVERIFY(b.busy());
            QVERIFY(b.selectPack("bbb-23"));
            {
                const QString cname = "drop_b_r23_f111";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DELETE FROM packs WHERE id = 'bbb-23'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.activePackId(), QString("aaa-23"));
            QVERIFY(b.lastError().contains("invalid JSON"));
        }

        // 3. F113: opinionated --pack "" exits 1 BEFORE constructing Backend or opening/migrating default pack local.db.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r23_empty_pack_reg.db";
            const QString up = env.path() + "/r23_empty_pack_up.db";
            const QString locDir = env.path() + "/r23_empty_pack_loc";
            const QString loc = locDir + "/local.db";
            createSyntheticUpstreamDb(up, "def-pack", "Def Pack", "s1", "T1");
            QVERIFY(QDir().mkpath(locDir));
            {
                Backend seed(reg, nullptr, false);
                QVERIFY(seed.addPack("def-pack", "Def Pack", "", up, loc, "", "", "", ""));
            }
            {
                const QString cname = "seed_leg_empty_pack";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("PRAGMA journal_mode = DELETE"));
                    QVERIFY(q.exec("CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)"));
                    QVERIFY(q.exec("INSERT INTO local_entries VALUES ('e-1', 'override', 'Legacy', 'S', 'B', 'override', '', '2026-12-16T00:00:00Z', '2026-12-16T00:00:00Z', 1)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            const QString binPath = QCoreApplication::applicationDirPath() + "/opinionated";
            QVERIFY(QFileInfo::exists(binPath));
            QProcess proc;
            QProcessEnvironment penv = QProcessEnvironment::systemEnvironment();
            penv.insert("HOME", env.home());
            penv.insert("XDG_DATA_HOME", env.path() + "/xdg_data");
            penv.insert("XDG_STATE_HOME", env.path() + "/xdg_state");
            penv.insert("OPINIONATED_REGISTRY_DB", reg);
            penv.insert("OPINIONATED_PREFS_DB", env.path() + "/prefs_empty.db");
            penv.insert("OPINIONATED_DISABLE_AUTODISCOVER", "1");
            penv.insert("QT_QPA_PLATFORM", "offscreen");
            proc.setProcessEnvironment(penv);
            proc.start(binPath, {"--pack", ""});
            QVERIFY(proc.waitForFinished(10000));
            QCOMPARE(proc.exitCode(), 1);
            QVERIFY(!QFileInfo::exists(loc + "-wal"));
            {
                const QString cname = "chk_empty_pack_unmigrated";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='local_meta'") && q.next());
                    QCOMPARE(q.value(0).toInt(), 0);
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
        }

        // 4. F109 (local_fts body UNINDEXED) + F120 (live local_meta schema_version='99') + F117 (in-flight upstream swap) + F121 (38-char corpus clone ID).
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r23_f109_reg.db";
            const QString packRoot = env.path() + "/packs/r23-u";
            QString up, cli;
            createPackRootWithCli(
                packRoot, "p23u", "Pack 23U", "p23u", "cli-23u",
                "#!/bin/sh\nif [ \"$1\" = \"status\" ]; then\n  sleep 0.25\n  printf '{\"update\":{\"state\":\"update-available\",\"remote_head\":\"bbbbbbbbbb\"}}'\nfi\n",
                &up, &cli);
            const QString longSlug = "very-long-corpus-slug-for-parity-check-123456";
            {
                const QString cname = "add_long_slug_up";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(up);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare("INSERT INTO problems VALUES (2, ?, 'Long Slug Problem', 'boot-kernel', 'SymLong', '', 'FixLong', '', 'low', 'rare', '', 'ok', 'high', '', '', '')");
                    q.addBindValue(longSlug);
                    QVERIFY(q.exec());
                    QVERIFY(q.exec("INSERT INTO problem_sources VALUES (2, 'https://example.invalid/source/2')"));
                    QVERIFY(q.exec("INSERT INTO problems_fts VALUES ('SymLong', 'Long Slug Problem', '', 'FixLong', '', 2)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            Backend b(reg, nullptr, false);
            const QString loc = env.path() + "/r23_f109_loc/local.db";
            QVERIFY(b.addPack("p23u", "Pack 23U", "", up, loc, cli, "", "", "", packRoot));
            QVERIFY(b.selectPack("p23u"));

            // F121: corpus clone ID uses slug.left(38), not 36.
            b.selectUpstream("corpus:" + longSlug);
            const QVariantMap cloneDraft = b.draftFromUpstream("corpus:" + longSlug, "clone");
            QCOMPARE(cloneDraft.value("id").toString(), QStringLiteral("clone-") + longSlug.left(38));

            // F117: Replace upstream.db WHILE runCheckUpdates is in flight -> stale "update-available" discarded!
            b.runCheckUpdates();
            QVERIFY(b.busy());
            const QString replUp = env.path() + "/repl_up_f117.db";
            QVERIFY(QFile::copy(up, replUp));
            {
                const QString cname = "bump_repl_up";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(replUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('built_at', '2026-12-16T12:00:00Z')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QVERIFY(std::rename(QFile::encodeName(replUp).constData(), QFile::encodeName(up).constData()) == 0);
            QTRY_VERIFY(!b.busy());
            QVERIFY(b.lastError().isEmpty());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));

            // F109: Live local_fts recreated with body UNINDEXED must degrade runVerifyHash().
            QVERIFY(!b.saveLocalEntry("e-fts", "device", "FTS", "S", "BodyText", "device", "", "", "", true, false).isEmpty());
            b.runVerifyHash();
            QCOMPARE(b.packStatus().value("localIntegrityOk").toBool(), true);
            {
                const QString cname = "unindexed_body_fts";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DROP TABLE local_fts"));
                    QVERIFY(q.exec("CREATE VIRTUAL TABLE local_fts USING fts5(title, summary, supersedes, tags, body UNINDEXED, entry_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\")"));
                    QVERIFY(q.exec("INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) SELECT rowid, title, COALESCE(summary,''), COALESCE(supersedes,''), COALESCE(tags,''), body, id FROM local_entries WHERE active = 1"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            b.runVerifyHash();
            QCOMPARE(b.packStatus().value("localIntegrityOk").toBool(), false);
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));

            // F120: Restore valid FTS, then set unsupported schema_version='99' -> must degrade live!
            {
                const QString cname = "bad_meta_ver";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DROP TABLE local_fts"));
                    QVERIFY(q.exec("CREATE VIRTUAL TABLE local_fts USING fts5(title, summary, supersedes, tags, body, entry_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\")"));
                    QVERIFY(q.exec("INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) SELECT rowid, title, COALESCE(summary,''), COALESCE(supersedes,''), COALESCE(tags,''), body, id FROM local_entries WHERE active = 1"));
                    QVERIFY(q.exec("UPDATE local_meta SET value = '99' WHERE key = 'schema_version'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            b.runVerifyHash();
            QCOMPARE(b.packStatus().value("localIntegrityOk").toBool(), false);
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
        }
    }

    void round24ConvergenceAndSecurity() {
        // 1. F114: 0-byte empty local.db created concurrently before saveLocalEntryForPack("__ABSENT__") is refused via O_CREAT|O_EXCL.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r24_f114_reg.db";
            const QString up = env.path() + "/r24_f114_up.db";
            const QString locDir = env.path() + "/r24_f114_loc";
            const QString loc = locDir + "/local.db";
            createSyntheticUpstreamDb(up, "p24a", "Pack 24A", "s24a", "Title 24A");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p24a", "Pack 24A", "", up, loc, "", "", "", ""));
            QVERIFY(b.selectPack("p24a"));
            QCOMPARE(b.captureLocalDbIdentityForDraft(), QString("__ABSENT__"));

            QVERIFY(QDir().mkpath(locDir));
            QVERIFY(write(loc, QByteArray()));
            QCOMPARE(QFileInfo(loc).size(), qint64(0));

            QCOMPARE(b.saveLocalEntryForPack("p24a", up, loc, "e-zero", "logbook", "T", "S", "Body", "tag", "", "", "", true, false, "", "__ABSENT__", "", "", false), QString());
            QVERIFY(b.lastError().contains("appeared after draft opened"));
            QCOMPARE(b.lastCreatedLocalDbIdentity(), QString());
            QVERIFY(!QFileInfo::exists(loc + "-wal"));
            QCOMPARE(QFileInfo(loc).size(), qint64(0));
        }

        // 2. F111: Removing pack A after pack B was externally deleted reconciles unregistered active pack B.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r24_f111_reg.db";
            const QString upA = env.path() + "/r24_f111_upA.db";
            const QString upB = env.path() + "/r24_f111_upB.db";
            createSyntheticUpstreamDb(upA, "aaa-24", "Alpha 24", "sa", "Alpha");
            createSyntheticUpstreamDb(upB, "bbb-24", "Beta 24", "sb", "Beta");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("aaa-24", "Alpha 24", "", upA, env.path() + "/l24a/local.db", "", "", "", ""));
            QVERIFY(b.addPack("bbb-24", "Beta 24", "", upB, env.path() + "/l24b/local.db", "", "", "", ""));
            QVERIFY(b.selectPack("bbb-24"));
            QCOMPARE(b.activePackId(), QString("bbb-24"));

            {
                const QString cname = "drop_b_r24_f111";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DELETE FROM packs WHERE id = 'bbb-24'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            QVERIFY(b.removePack("aaa-24"));
            QCOMPARE(b.activePackId(), QString());
            QCOMPARE(b.saveLocalEntry("e-fail-unreg", "logbook", "Should Fail", "S", "Body", "tag", "", "", "", true, false), QString());
            QVERIFY(b.lastError().contains("No active pack configured"));
        }

        // 3. F117 (pre-check external upstream swap) + F125 (truncated >1 MiB update JSON) + F123 (skill clone ID/title parity).
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r24_f117_reg.db";
            const QString packRoot = env.path() + "/packs/r24-u";
            const QString modeFlag = env.path() + "/cli_mode";
            QVERIFY(write(modeFlag, "normal\n"));
            QString up, cli;
            const QByteArray script =
                "#!/bin/sh\n"
                "MODE=$(cat '" + modeFlag.toUtf8() + "' 2>/dev/null || echo normal)\n"
                "if [ \"$1\" = \"status\" ]; then\n"
                "  if [ \"$MODE\" = \"truncate\" ]; then\n"
                "    python3 -c 'import sys; sys.stdout.write(\"{\\\"update\\\":{\\\"state\\\":\\\"update-available\\\",\\\"pad\\\":\\\"\" + (\"x\" * 1100000) + \"\\\"}}\")'\n"
                "  else\n"
                "    printf '{\"update\":{\"state\":\"update-available\",\"remote_head\":\"cccccccccc\"}}'\n"
                "  fi\n"
                "fi\n";
            createPackRootWithCli(packRoot, "p24u", "Pack 24U", "p24u", "cli-24u", script, &up, &cli);

            // Seed skill 'demo' docs (SKILL.md + refs/guide.md) in upstream.db.
            {
                const QString cname = "seed_demo_skill_f123";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(up);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT INTO skills VALUES ('demo', 'Demo skill', '[\"SKILL.md\",\"refs/guide.md\"]')"));
                    QVERIFY(q.exec("INSERT INTO skill_docs VALUES (2, 'demo', 'SKILL.md', 'Demo Skill', '# Demo Body')"));
                    QVERIFY(q.exec("INSERT INTO skill_docs VALUES (3, 'demo', 'refs/guide.md', 'Guide Doc', '# Guide Body')"));
                    QVERIFY(q.exec("INSERT INTO skill_sections VALUES (2, 'demo:SKILL.md#1', 'demo', 'SKILL.md', 'Demo Skill', 1, 1, '# Demo Body')"));
                    QVERIFY(q.exec("INSERT INTO skill_sections VALUES (3, 'demo:refs/guide.md#1', 'demo', 'refs/guide.md', 'Guide Doc', 1, 1, '# Guide Body')"));
                    QVERIFY(q.exec("INSERT INTO skill_sections_fts VALUES ('Demo Skill', 'demo', 'SKILL.md', '# Demo Body', 'demo:SKILL.md#1')"));
                    QVERIFY(q.exec("INSERT INTO skill_sections_fts VALUES ('Guide Doc', 'demo', 'refs/guide.md', '# Guide Body', 'demo:refs/guide.md#1')"));
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('skill_count', '2')"));
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('doc_count', '3')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            Backend b(reg, nullptr, false);
            const QString loc = env.path() + "/r24_f117_loc/local.db";
            QVERIFY(b.addPack("p24u", "Pack 24U", "", up, loc, cli, "", "", "", packRoot));
            QVERIFY(b.selectPack("p24u"));

            // F123: skill clone ID and title match Core engine.py.
            b.selectUpstream("skill:demo/SKILL.md");
            const QVariantMap skDraft = b.draftFromUpstream("skill:demo/SKILL.md", "clone");
            QCOMPARE(skDraft.value("id").toString(), QString("clone-demo-skill"));
            QCOMPARE(skDraft.value("title").toString(), QString("Local copy: demo/SKILL.md"));
            b.selectUpstream("skill:demo/refs/guide.md");
            const QVariantMap refDraft = b.draftFromUpstream("skill:demo/refs/guide.md", "clone");
            QCOMPARE(refDraft.value("id").toString(), QString("clone-demo-guide"));
            QCOMPARE(refDraft.value("title").toString(), QString("Local copy: demo/refs/guide.md"));

            // F117: Rebuild upstream.db BEFORE runCheckUpdates() -> fresh update-available MUST be preserved!
            const QString preReplUp = env.path() + "/pre_repl_up_f117.db";
            QVERIFY(QFile::copy(up, preReplUp));
            {
                const QString cname = "bump_pre_repl_up";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(preReplUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('built_at', '2026-12-16T13:00:00Z')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QVERIFY(std::rename(QFile::encodeName(preReplUp).constData(), QFile::encodeName(up).constData()) == 0);

            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QVERIFY(b.lastError().isEmpty());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("update-available"));
            QCOMPARE(b.packStatus().value("remoteHead").toString(), QString("cccccccccc"));

            // F125: > 1 MiB truncated JSON clears cached update-available and reports failure/truncation.
            QVERIFY(write(modeFlag, "truncate\n"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QVERIFY(b.lastError().contains("truncated"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));
        }

        // 4. F122: Failed entry save after ensureLocalSchema(true) creates DB updates QML editOriginalDbIdentity so retry succeeds.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r24_f122_reg.db";
            const QString up = env.path() + "/r24_f122_up.db";
            const QString loc = env.path() + "/r24_f122_loc/local.db";
            createSyntheticUpstreamDb(up, "p24c", "Pack 24C", "s24c", "Title 24C");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p24c", "Pack 24C", "", up, loc, "", "", "", ""));
            QVERIFY(b.selectPack("p24c"));

            Theme theme(env.path() + "/missing-theme", nullptr, env.path() + "/missing-hyprctl");
            Translator translator("en");
            QQmlApplicationEngine engine;
            engine.rootContext()->setContextProperty("translator", &translator);
            engine.rootContext()->setContextProperty("theme", &theme);
            engine.rootContext()->setContextProperty("backend", &b);
            engine.rootContext()->setContextProperty("initialTab", QString("local"));
            engine.load(QUrl("qrc:/Main.qml"));
            QVERIFY(!engine.rootObjects().isEmpty());
            auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
            QVERIFY(window);
            QVERIFY(QTest::qWaitForWindowExposed(window));

            QMetaObject::invokeMethod(window, "startNewLocalEntry", Q_ARG(QVariant, QVariant()), Q_ARG(QVariant, -1));
            QCOMPARE(window->property("editOriginalDbIdentity").toString(), QString("__ABSENT__"));
            window->setProperty("editId", QString("retry-f122"));
            window->setProperty("localIdExplicit", true);
            window->setProperty("editTitle", QString("Retry F122"));
            window->setProperty("editBody", QString("Retry Body F122"));
            window->setProperty("editDirty", true);

            // Inject a temporary BEFORE INSERT trigger right as ensureLocalSchema(true) creates local.db.
            QMetaObject::Connection conn;
            conn = QObject::connect(&b, &Backend::localDbIdentityChanged, &b, [&]() {
                QObject::disconnect(conn);
                const QString cname = "trig_fail_f122";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    if (db.open()) {
                        QSqlQuery q(db);
                        q.exec("CREATE TRIGGER fail_once_f122 BEFORE INSERT ON local_entries "
                               "BEGIN SELECT RAISE(ABORT, 'simulated insert failure'); END");
                        db.close();
                    }
                }
                QSqlDatabase::removeDatabase(cname);
            });

            QVariant firstRet;
            QVERIFY(QMetaObject::invokeMethod(window, "saveCurrentLocal", Q_RETURN_ARG(QVariant, firstRet)));
            QVERIFY(!firstRet.toBool());
            QVERIFY(b.lastError().contains("simulated insert failure"));
            QVERIFY(!b.lastCreatedLocalDbIdentity().isEmpty());
            QCOMPARE(window->property("editOriginalDbIdentity").toString(), b.lastCreatedLocalDbIdentity());

            {
                const QString cname = "drop_trig_f122";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DROP TRIGGER fail_once_f122"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            QVariant secondRet;
            QVERIFY(QMetaObject::invokeMethod(window, "saveCurrentLocal", Q_RETURN_ARG(QVariant, secondRet)));
            QVERIFY(secondRet.toBool());
            QCOMPARE(b.selectedLocal().value("id").toString(), QString("retry-f122"));
        }
    }

    void round25ConvergenceAndSecurity() {
        // 1. F111: Removing already-externally-deleted active pack B reconciles active state even when DELETE affects 0 rows.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r25_f111_reg.db";
            const QString up = env.path() + "/r25_f111_up.db";
            createSyntheticUpstreamDb(up, "bbb-25", "Beta 25", "s25", "Title 25");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("bbb-25", "Beta 25", "", up, env.path() + "/l25b/local.db", "", "", "", ""));
            QCOMPARE(b.activePackId(), QString("bbb-25"));
            {
                const QString cname = "drop_b_r25_f111";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DELETE FROM packs WHERE id = 'bbb-25'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QVERIFY(!b.removePack("bbb-25"));
            QVERIFY(b.lastError().contains("not present"));
            QCOMPARE(b.activePackId(), QString());
            QCOMPARE(b.saveLocalEntry("e-fail", "logbook", "Should Fail", "S", "Body", "tag", "", "", "", true, false), QString());
            QVERIFY(b.lastError().contains("No active pack configured"));
        }

        // 2. F122 (initialization failure after O_CREAT|O_EXCL via setFailProcFdCountdownForTest) + F114 (direct ensureLocalSchema(true) EEXIST).
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r25_f122_reg.db";
            const QString up = env.path() + "/r25_f122_up.db";
            const QString locRaceDir = env.path() + "/r25_f114_race_loc";
            const QString locRace = locRaceDir + "/local.db";
            createSyntheticUpstreamDb(up, "p25r", "Pack 25R", "s25r", "Title 25R");

            Backend bRace(reg, nullptr, false);
            QVERIFY(bRace.addPack("p25r", "Pack 25R", "", up, locRace, "", "", "", ""));
            QVERIFY(bRace.selectPack("p25r"));
            QVERIFY(QDir().mkpath(locRaceDir));
            QVERIFY(write(locRace, QByteArray()));
            QVERIFY(!bRace.ensureLocalSchema(true));
            QVERIFY(bRace.lastError().contains("appeared after draft opened"));
            QVERIFY(!QFileInfo::exists(locRace + "-wal"));
            QCOMPARE(QFileInfo(locRace).size(), qint64(0));

            const QString upRetry = env.path() + "/r25_f122_retry_up.db";
            const QString locRetry = env.path() + "/r25_f122_retry_loc/local.db";
            createSyntheticUpstreamDb(upRetry, "p25retry", "Pack 25 Retry", "s25ret", "Title 25 Retry");
            QVERIFY(bRace.addPack("p25retry", "Pack 25 Retry", "", upRetry, locRetry, "", "", "", ""));
            QVERIFY(bRace.selectPack("p25retry"));

            Theme theme(env.path() + "/missing-theme", nullptr, env.path() + "/missing-hyprctl");
            Translator translator("en");
            QQmlApplicationEngine engine;
            engine.rootContext()->setContextProperty("translator", &translator);
            engine.rootContext()->setContextProperty("theme", &theme);
            engine.rootContext()->setContextProperty("backend", &bRace);
            engine.rootContext()->setContextProperty("initialTab", QString("local"));
            engine.load(QUrl("qrc:/Main.qml"));
            QVERIFY(!engine.rootObjects().isEmpty());
            auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
            QVERIFY(window);
            QVERIFY(QTest::qWaitForWindowExposed(window));

            QMetaObject::invokeMethod(window, "startNewLocalEntry", Q_ARG(QVariant, QVariant()), Q_ARG(QVariant, -1));
            QCOMPARE(window->property("editOriginalDbIdentity").toString(), QString("__ABSENT__"));
            window->setProperty("editId", QString("init-retry-f122"));
            window->setProperty("localIdExplicit", true);
            window->setProperty("editTitle", QString("Init Retry"));
            window->setProperty("editBody", QString("Body Init Retry"));
            window->setProperty("editDirty", true);

            Backend::setFailProcFdCountdownForTest(4);
            QVariant firstRet;
            QVERIFY(QMetaObject::invokeMethod(window, "saveCurrentLocal", Q_RETURN_ARG(QVariant, firstRet)));
            Backend::setFailProcFdCountdownForTest(0);
            QVERIFY(!firstRet.toBool());
            QVERIFY(!bRace.lastCreatedLocalDbIdentity().isEmpty());
            QCOMPARE(window->property("editOriginalDbIdentity").toString(), bRace.lastCreatedLocalDbIdentity());

            QVariant secondRet;
            QVERIFY(QMetaObject::invokeMethod(window, "saveCurrentLocal", Q_RETURN_ARG(QVariant, secondRet)));
            QVERIFY(secondRet.toBool());
            QCOMPARE(bRace.selectedLocal().value("id").toString(), QString("init-retry-f122"));
        }

        // 3. F117 (absent upstream.db preserves Core rebuild-needed) + F126 (structurally invalid '{}' status JSON fails).
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r25_f117_reg.db";
            const QString packRoot = env.path() + "/packs/r25-abs";
            const QString modeFlag = env.path() + "/status_mode";
            QVERIFY(write(modeFlag, "rebuild\n"));
            QString up, cli;
            const QByteArray script =
                "#!/bin/sh\n"
                "MODE=$(cat '" + modeFlag.toUtf8() + "' 2>/dev/null || echo rebuild)\n"
                "if [ \"$1\" = \"status\" ]; then\n"
                "  if [ \"$MODE\" = \"empty_obj\" ]; then\n"
                "    printf '{}'\n"
                "  else\n"
                "    printf '{\"update\":{\"state\":\"rebuild-needed\",\"remote_head\":\"\"}}'\n"
                "  fi\n"
                "fi\n";
            createPackRootWithCli(packRoot, "p25abs", "Pack 25 Abs", "p25abs", "cli-25abs", script, &up, &cli);
            QVERIFY(write(packRoot + "/.skillpack-manifest.json",
                          "{\"pack_id\":\"p25abs\",\"skill_name\":\"p25abs\",\"cli_name\":\"cli-25abs\",\"env_prefix\":\"CLI_25ABS\"}\n"));
            QVERIFY(QFile::remove(up));

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p25abs", "Pack 25 Abs", "", up, env.path() + "/l25abs/local.db", cli, "", "", "", packRoot));
            QVERIFY(b.selectPack("p25abs"));
            QVERIFY(!QFileInfo::exists(up));

            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QVERIFY(b.lastError().isEmpty());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("rebuild-needed"));

            QVERIFY(write(modeFlag, "empty_obj\n"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QVERIFY(b.lastError().contains("invalid JSON"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));
        }

        // 4. F127: BLOB skill_docs.body and invalid skills.files_json fail upstreamSchemaOk and disable cloning.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r25_f127_reg.db";
            const QString upBlob = env.path() + "/up_blob_doc.db";
            const QString upMissing = env.path() + "/up_missing_doc.db";
            createSyntheticUpstreamDb(upBlob, "p25b", "Pack 25B", "s1", "T1");
            createSyntheticUpstreamDb(upMissing, "p25m", "Pack 25M", "s1", "T1");

            {
                const QString cname = "seed_blob_doc_f127";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(upBlob);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE skill_docs SET body = CAST('blobbody' AS BLOB) WHERE skill_name = 'omarchy'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            {
                const QString cname = "seed_missing_doc_f127";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(upMissing);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE skills SET files_json = '[\"SKILL.md\",\"missing.md\"]' WHERE name = 'omarchy'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p25b", "Pack 25B", "", upBlob, env.path() + "/l25b/local.db", "", "", "", ""));
            QVERIFY(b.selectPack("p25b"));
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());
            QVERIFY(!b.upstreamHealthy());

            QVERIFY(b.addPack("p25m", "Pack 25M", "", upMissing, env.path() + "/l25m/local.db", "", "", "", ""));
            QVERIFY(b.selectPack("p25m"));
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());
            QVERIFY(!b.upstreamHealthy());
        }
    }

    void round26ConvergenceAndSecurity() {
        // 1. F119: Retrying a failed first save refuses a swapped legacy DB under local.lock BEFORE schema migration.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r26_f119_reg.db";
            const QString up = env.path() + "/r26_f119_up.db";
            const QString locDir = env.path() + "/r26_f119_loc";
            const QString loc = locDir + "/local.db";
            createSyntheticUpstreamDb(up, "p26r", "Pack 26R", "s26r", "Title 26R");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p26r", "Pack 26R", "", up, loc, "", "", "", ""));
            QVERIFY(b.selectPack("p26r"));

            Backend::setFailProcFdCountdownForTest(4);
            const QString failId = b.saveLocalEntryForPack(
                "p26r", up, loc, "first-f119", "device", "Title", "Sum", "Body", "tags",
                "", "", "", true, false, "", "__ABSENT__", "", "", true);
            Backend::setFailProcFdCountdownForTest(0);
            QVERIFY(failId.isEmpty());
            const QString createdIdent = b.lastCreatedLocalDbIdentity();
            QVERIFY(!createdIdent.isEmpty());

            // Create swapTmp before removing loc so filesystems that immediately reuse unlinked inodes give it a distinct inode.
            const QString swapTmp = loc + ".swap";
            {
                const QString cname = "seed_swap_r26_f119";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(swapTmp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec(
                        "CREATE TABLE local_entries ("
                        "id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override','device','logbook')), "
                        "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)"));
                    QVERIFY(q.exec(
                        "INSERT INTO local_entries VALUES ('foreign', 'device', 'Foreign', '', 'keep', 'device', '', "
                        "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QCOMPARE(std::rename(QFile::encodeName(swapTmp).constData(), QFile::encodeName(loc).constData()), 0);
            QVERIFY(QFile::setPermissions(loc, QFile::ReadOwner | QFile::WriteOwner));
            struct stat stSwapped {};
            QCOMPARE(::stat(QFile::encodeName(loc).constData(), &stSwapped), 0);
            const QString swappedIdent = QStringLiteral("%1:%2")
                .arg(static_cast<quint64>(stSwapped.st_dev))
                .arg(static_cast<quint64>(stSwapped.st_ino));
            QVERIFY(swappedIdent != createdIdent);

            const QString retryId = b.saveLocalEntryForPack(
                "p26r", up, loc, "first-f119", "device", "Title", "Sum", "Body", "tags",
                "", "", "", true, false, "", createdIdent, "", "", true);
            QVERIFY(retryId.isEmpty());
            QVERIFY(b.lastError().contains("replaced"));
            QVERIFY(!QFileInfo::exists(loc + "-wal"));
            {
                const QString cname = "chk_swap_untouched_r26";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='local_meta'") && q.next());
                    QCOMPARE(q.value(0).toInt(), 0);
                    QVERIFY(q.exec("SELECT count(*) FROM local_entries WHERE id='foreign'") && q.next());
                    QCOMPARE(q.value(0).toInt(), 1);
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
        }

        // 2. F111 (post-commit addPack failure reconciles active pack) + F130 (failed SQL DELETE does not switch active pack).
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r26_f111_f130_reg.db";
            const QString up1 = env.path() + "/r26_up1.db";
            const QString up2 = env.path() + "/r26_up2.db";
            const QString upB = env.path() + "/r26_upB.db";
            const QString loc1 = env.path() + "/r26_loc1/local.db";
            const QString loc2 = env.path() + "/r26_loc2/local.db";
            const QString locB = env.path() + "/r26_locB/local.db";
            createSyntheticUpstreamDb(up1, "p26a", "Pack 26A", "s1", "T1");
            createSyntheticUpstreamDb(up2, "p26a", "Pack 26A", "s1", "T1");
            createSyntheticUpstreamDb(upB, "p26b", "Pack 26B", "s2", "T2");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p26a", "Pack 26A", "", up1, loc1, "", "", "", ""));
            QVERIFY(b.selectPack("p26a"));

            Backend::setFailProcFdCountdownForTest(3);
            QVERIFY(!b.addPack("p26a", "Pack 26A", "", up2, loc2, "", "", "", ""));
            Backend::setFailProcFdCountdownForTest(0);
            QVERIFY(b.lastError().contains("open file descriptors"));
            QCOMPARE(b.activeLocalDb(), QFileInfo(loc2).absoluteFilePath());

            QVERIFY(b.addPack("p26b", "Pack 26B", "", upB, locB, "", "", "", ""));
            QVERIFY(b.selectPack("p26b"));
            QCOMPARE(b.activePackId(), QString("p26b"));

            {
                const QString cname = "trig_block_del_r26";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("CREATE TRIGGER deny_del_p26b BEFORE DELETE ON packs FOR EACH ROW WHEN OLD.id = 'p26b' "
                                   "BEGIN SELECT RAISE(ABORT, 'blocked-by-trigger'); END;"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QVERIFY(!b.removePack("p26b"));
            QVERIFY(b.lastError().contains("blocked-by-trigger"));
            QCOMPARE(b.activePackId(), QString("p26b"));
        }

        // 3. F126 (no-upstream-repo allowed) + F127 (invalid UTF-8 in skill_docs.body) + F128 (SKILL.md in files_json) + F129 (asset size/sha256).
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r26_up_checks_reg.db";
            const QString packRoot = env.path() + "/packs/r26-norepo";
            QString upCli, cli;
            createPackRootWithCli(
                packRoot, "p26nr", "Pack 26 NoRepo", "p26nr", "cli-26nr",
                "#!/bin/sh\nif [ \"$1\" = \"status\" ]; then printf '{\"update\":{\"state\":\"no-upstream-repo\",\"remote_head\":\"\"}}'; fi\n",
                &upCli, &cli);
            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p26nr", "Pack 26 NoRepo", "", upCli, env.path() + "/l26nr/local.db", cli, "", "", "", packRoot));
            QVERIFY(b.selectPack("p26nr"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QVERIFY(b.lastError().isEmpty());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("no-upstream-repo"));

            auto checkDegraded = [&](const QString &slug, const QString &sql) {
                const QString badUp = env.path() + "/r26_" + slug + ".db";
                createSyntheticUpstreamDb(badUp, "pk-" + slug, "Pack " + slug, "s1", "T1");
                {
                    const QString cname = "seed_r26_" + slug;
                    {
                        QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                        db.setDatabaseName(badUp);
                        QVERIFY(db.open());
                        QSqlQuery q(db);
                        QVERIFY(q.exec(sql));
                        db.close();
                    }
                    QSqlDatabase::removeDatabase(cname);
                }
                QVERIFY(b.addPack("pk-" + slug, "Pack " + slug, "", badUp, env.path() + "/l_" + slug + "/local.db", "", "", "", ""));
                QVERIFY(b.selectPack("pk-" + slug));
                QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());
                QVERIFY(!b.upstreamHealthy());
            };

            checkDegraded("f127-badutf8", "UPDATE skill_docs SET body = CAST(X'80' AS TEXT) WHERE skill_name = 'omarchy'");
            checkDegraded("f128-emptyfj", "UPDATE skills SET files_json = '[]' WHERE name = 'omarchy'");
            checkDegraded("f129-badsha",
                          "INSERT INTO assets VALUES ('a.sh', 'omarchy', 'a.sh', 493, 'deadbeef', 4, X'6563686f')");
            checkDegraded("f129-badsize",
                          "INSERT INTO assets VALUES ('a.sh', 'omarchy', 'a.sh', 493, "
                          "'092c79e8f80e559e404bcf660c48f3522b67aba9ff1484b0367e1a4ddef7431d', 99, X'6563686f')");

            // Other doc present WITHOUT 'SKILL.md' inside files_json must also degrade.
            const QString upOtherOnly = env.path() + "/r26_other_only.db";
            createSyntheticUpstreamDb(upOtherOnly, "pk-other", "Pack Other", "s1", "T1");
            {
                const QString cname = "seed_r26_other_only";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(upOtherOnly);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT INTO skill_docs VALUES (2, 'omarchy', 'other.md', 'Other', 'Body')"));
                    QVERIFY(q.exec("UPDATE skills SET files_json = '[\"other.md\"]' WHERE name = 'omarchy'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QVERIFY(b.addPack("pk-other", "Pack Other", "", upOtherOnly, env.path() + "/l_other/local.db", "", "", "", ""));
            QVERIFY(b.selectPack("pk-other"));
            QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());
        }
    }

    void round27ConvergenceAndSecurity() {
        // 1. F131: Backend constructor must not load, select, or migrate registry packs if initRegistry() fails.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r27_f131_reg.db";
            const QString up = env.path() + "/r27_f131_up.db";
            const QString locDir = env.path() + "/r27_f131_loc";
            const QString loc = locDir + "/local.db";
            createSyntheticUpstreamDb(up, "p27i", "Pack 27 Init", "s1", "T1");
            {
                Backend seed(reg, nullptr, false);
                QVERIFY(seed.addPack("p27i", "Pack 27 Init", "", up, loc, "", "", "", ""));
            }
            QVERIFY(QDir().mkpath(locDir));
            {
                const QString cname = "seed_leg_f131";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec(
                        "CREATE TABLE local_entries ("
                        "id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override','device','logbook')), "
                        "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            Backend::setFailProcFdCountdownForTest(4);
            Backend bFail(reg, nullptr, false);
            Backend::setFailProcFdCountdownForTest(0);
            QVERIFY(bFail.activePackId().isEmpty());
            QVERIFY(bFail.packs().isEmpty());
            QVERIFY(!bFail.lastError().isEmpty());
            QVERIFY(!QFileInfo::exists(loc + "-wal"));
        }

        // 2. F111: Re-registering active pack with same DB paths & empty cli_path reconciles even after post-commit failure.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r27_f111_cli_reg.db";
            const QString packRoot = env.path() + "/packs/r27-cli";
            QString up, cli;
            createPackRootWithCli(
                packRoot, "p27c", "Pack 27 CLI", "p27c", "cli-27",
                "#!/bin/sh\necho RAN\n", &up, &cli);
            const QString loc = env.path() + "/r27_f111_loc/local.db";

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p27c", "Pack 27 CLI", "", up, loc, cli, "", "", "", packRoot));
            QVERIFY(b.selectPack("p27c"));
            QCOMPARE(b.activePackId(), QString("p27c"));

            Backend::setFailProcFdCountdownForTest(3);
            QVERIFY(!b.addPack("p27c", "Pack 27 CLI", "", up, loc, "", "", "", "", ""));
            Backend::setFailProcFdCountdownForTest(0);
            QVERIFY(b.lastError().contains("open file descriptors"));

            b.runDiscoverSave();
            QTRY_VERIFY(!b.busy());
            QVERIFY(b.lastError().contains("not configured") || b.lastError().contains("Missing"));
        }

        // 3. F132: Invalid UTF-8 bytes in archived local_entries.body fail validation and cannot be lossy-rewritten.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r27_f132_reg.db";
            const QString up = env.path() + "/r27_f132_up.db";
            const QString loc = env.path() + "/r27_f132_loc/local.db";
            createSyntheticUpstreamDb(up, "p27l", "Pack 27 Loc", "s1", "T1");

            QString ident;
            {
                Backend b(reg, nullptr, false);
                QVERIFY(b.addPack("p27l", "Pack 27 Loc", "", up, loc, "", "", "", ""));
                QVERIFY(b.selectPack("p27l"));
                QCOMPARE(b.saveLocalEntry("e-arch", "override", "Orig", "", "Body", "", "", "", "", true, false), QString("e-arch"));
                QVERIFY(b.setLocalActive("e-arch", false));
                ident = b.activeLocalDbIdentity();
                QVERIFY(b.packStatus().value("localIntegrityOk").toBool());
                QCOMPARE(b.packStatus().value("health").toString(), QString("healthy"));
            }
            {
                const QString cname = "corrupt_arch_f132";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE local_entries SET body = CAST(X'80' AS TEXT) WHERE id = 'e-arch'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            Backend b2(reg, nullptr, false);
            QVERIFY(b2.lastError().contains("UTF-8"));
            QVERIFY(!b2.packStatus().value("localIntegrityOk").toBool());
            QCOMPARE(b2.packStatus().value("health").toString(), QString("degraded"));
            const QString res = b2.saveLocalEntryForPack(
                "p27l", up, loc, "e-arch", "override", "NewTitle", "", "ReplacedBody", "", "", "", "", false, false, "",
                ident, "", "", false);
            QVERIFY(res.isEmpty());
        }

        // 4. F133: Upstream problems.verify BLOB and invalid/out-of-range skill_sections.level fail upstreamSchemaOk.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r27_f133_reg.db";
            Backend b(reg, nullptr, false);
            for (const auto &item : QList<QPair<QString, QString>>{
                     {QStringLiteral("prob-blob"), QStringLiteral("UPDATE problems SET verify = X'80' WHERE slug = 's1'")},
                     {QStringLiteral("src-null"), QStringLiteral("DROP TABLE problem_sources; CREATE TABLE problem_sources (problem_id INTEGER NOT NULL, url TEXT); INSERT INTO problem_sources VALUES (1, NULL)")},
                     {QStringLiteral("lvl-str"), QStringLiteral("UPDATE skill_sections SET level = 'invalid' WHERE skill_name = 'omarchy'")},
                     {QStringLiteral("lvl-oob"), QStringLiteral("UPDATE skill_sections SET level = 99 WHERE skill_name = 'omarchy'")},
                 }) {
                const QString badUp = env.path() + "/r27_" + item.first + ".db";
                createSyntheticUpstreamDb(badUp, "pk-" + item.first, "Pack " + item.first, "s1", "T1");
                {
                    const QString cname = "seed_r27_" + item.first;
                    {
                        QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                        db.setDatabaseName(badUp);
                        QVERIFY(db.open());
                        QSqlQuery q(db);
                        for (const QString &stmt : item.second.split(';', Qt::SkipEmptyParts)) {
                            const QString trimmed = stmt.trimmed();
                            if (!trimmed.isEmpty())
                                QVERIFY(q.exec(trimmed));
                        }
                        db.close();
                    }
                    QSqlDatabase::removeDatabase(cname);
                }
                QVERIFY(b.addPack("pk-" + item.first, "Pack " + item.first, "", badUp, env.path() + "/l_" + item.first + "/local.db", "", "", "", ""));
                QVERIFY(b.selectPack("pk-" + item.first));
                QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());
                QVERIFY(!b.upstreamHealthy());
            }
        }

        // 5. F119 (lock-wait race): DB swapped AFTER preliminary identity check while retry waits for local.lock.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r27_lockrace_reg.db";
            const QString up = env.path() + "/r27_lockrace_up.db";
            const QString locDir = env.path() + "/r27_lockrace_loc";
            const QString loc = locDir + "/local.db";
            createSyntheticUpstreamDb(up, "p27race", "Pack 27 Race", "s1", "T1");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p27race", "Pack 27 Race", "", up, loc, "", "", "", ""));
            QVERIFY(b.selectPack("p27race"));

            Backend::setFailProcFdCountdownForTest(4);
            QVERIFY(b.saveLocalEntryForPack(
                "p27race", up, loc, "id-race", "device", "Title", "Sum", "Body", "tags",
                "", "", "", true, false, "", "__ABSENT__", "", "", true).isEmpty());
            Backend::setFailProcFdCountdownForTest(0);
            const QString createdIdent = b.lastCreatedLocalDbIdentity();
            QVERIFY(!createdIdent.isEmpty());

            const QString swapTmp = loc + ".lockswap";
            {
                const QString cname = "seed_lockrace_f119";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(swapTmp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec(
                        "CREATE TABLE local_entries ("
                        "id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override','device','logbook')), "
                        "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)"));
                    QVERIFY(q.exec(
                        "INSERT INTO local_entries VALUES ('foreign-locked', 'device', 'Foreign', '', 'keep', 'device', '', "
                        "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QVERIFY(QFile::setPermissions(swapTmp, QFile::ReadOwner | QFile::WriteOwner));

            const QByteArray lockBa = QFile::encodeName(locDir + "/local.lock");
            const QByteArray swapBa = QFile::encodeName(swapTmp);
            const QByteArray locBa = QFile::encodeName(loc);
            int lfd = ::open(lockBa.constData(), O_CREAT | O_RDWR | O_CLOEXEC, 0600);
            QVERIFY(lfd >= 0);
            QCOMPARE(::flock(lfd, LOCK_EX), 0);

            std::promise<void> beforeLockPromise;
            std::future<void> beforeLockFuture = beforeLockPromise.get_future();
            std::atomic<bool> hookRan{false};
            auto resetHook = qScopeGuard([] { Backend::setBeforeLocalLockAcquireHookForTest(nullptr); });
            Backend::setBeforeLocalLockAcquireHookForTest([&beforeLockPromise, &hookRan]() {
                hookRan.store(true);
                beforeLockPromise.set_value();
            });

            std::thread releaser([lfd, swapBa, locBa, &beforeLockFuture]() {
                const bool ready = (beforeLockFuture.wait_for(std::chrono::seconds(5)) == std::future_status::ready);
                if (ready) {
                    std::this_thread::sleep_for(std::chrono::milliseconds(30));
                    std::rename(swapBa.constData(), locBa.constData());
                }
                ::flock(lfd, LOCK_UN);
                ::close(lfd);
            });

            const QString saved = b.saveLocalEntryForPack(
                "p27race", up, loc, "id-race", "device", "Title", "Sum", "Body", "tags",
                "", "", "", true, false, "", createdIdent, "", "", true);
            releaser.join();

            QVERIFY(hookRan.load());
            QVERIFY(saved.isEmpty());
            QVERIFY(b.lastError().contains("while editor was open"));
            QVERIFY(!QFileInfo::exists(loc + "-wal"));
            {
                const QString cname = "chk_lockrace_untouched";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='local_meta'") && q.next());
                    QCOMPARE(q.value(0).toInt(), 0);
                    QVERIFY(q.exec("SELECT count(*) FROM local_entries WHERE id='foreign-locked'") && q.next());
                    QCOMPARE(q.value(0).toInt(), 1);
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
        }
    }

    void round28ConvergenceAndSecurity() {
        // 1. F111: External cli_path clearing during maintenance completion refreshes active pack and invalidates cache.
        for (const bool dirtyEditor : {false, true}) {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r28_f111_reg.db";
            const QString loc = env.path() + "/r28_f111_loc/local.db";
            const QString packRoot = env.path() + "/r28_f111_root";
            QString up, cliPath;
            createPackRootWithCli(
                packRoot,
                "p28cli",
                "Pack 28 CLI",
                "p28-skill",
                "p28cli",
                "#!/bin/sh\nsleep 0.25\nprintf '{\"ok\":true,\"update\":{\"state\":\"up-to-date\",\"upstream_repo\":\"owner/repo\",\"remote_head\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\"}}\\n'\n",
                &up,
                &cliPath);
            {
                const QString cname = "seed_r28_repo";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(up);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('upstream_repo', 'owner/repo')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p28cli", "Pack 28 CLI", "", up, loc, cliPath, "", "owner/repo", "", packRoot));
            QVERIFY(b.selectPack("p28cli"));
            if (dirtyEditor)
                b.setEditorDirty(true);

            b.runCheckUpdates();
            QVERIFY(b.busy());
            {
                const QString cname = "clear_cli_inflight_r28";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE packs SET cli_path = '' WHERE id = 'p28cli'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("cliPath").toString(), QString());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));

            b.runDiscoverSave();
            QTRY_VERIFY(!b.busy());
            QVERIFY(b.lastError().contains("not configured") || b.lastError().contains("Missing"));
        }

        // 2. F132: Invalid UTF-8 written between ensureLocalSchema and save transaction blocks saveLocalEntry without overwriting raw bytes.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r28_f132_reg.db";
            const QString up = env.path() + "/r28_f132_up.db";
            const QString loc = env.path() + "/r28_f132_loc/local.db";
            createSyntheticUpstreamDb(up, "p28utf", "Pack 28 UTF8", "s1", "T1");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p28utf", "Pack 28 UTF8", "", up, loc, "", "", "", ""));
            QVERIFY(b.selectPack("p28utf"));
            QCOMPARE(b.saveLocalEntry("e-r28", "device", "OrigTitle", "", "OrigBody", "", "", "", "", true, false), QString("e-r28"));

            auto resetSaveHook = qScopeGuard([] { Backend::setBeforeLocalSaveLockHookForTest(nullptr); });
            Backend::setBeforeLocalSaveLockHookForTest([&loc]() {
                const QString cname = "race_corrupt_utf8_r28";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE local_entries SET body = CAST(X'80' AS TEXT) WHERE id = 'e-r28'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            });

            const QString saved = b.saveLocalEntry("e-r28", "device", "NewTitle", "", "NewBody", "", "", "", "", false, false);
            QVERIFY(saved.isEmpty());
            QVERIFY(b.lastError().contains("UTF-8"));
            {
                const QString cname = "chk_raw_utf8_preserved_r28";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT title, hex(CAST(body AS BLOB)) FROM local_entries WHERE id = 'e-r28'") && q.next());
                    QCOMPARE(q.value(0).toString(), QString("OrigTitle"));
                    QCOMPARE(q.value(1).toString(), QString("80"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
        }

        // 3. F133 + F134: NULL categories.label, bad meta JSON/commit/repo, and invalid UTF-8 meta fail validation; uppercase valid SHA normalizes.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r28_f133_reg.db";
            Backend b(reg, nullptr, false);

            for (const auto &item : QList<QPair<QString, QString>>{
                     {QStringLiteral("cat-null"), QStringLiteral("DROP TABLE categories; CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT); INSERT INTO categories VALUES ('cat1', NULL)")},
                     {QStringLiteral("bad-commit"), QStringLiteral("INSERT OR REPLACE INTO meta VALUES ('git_commit', 'not-a-sha')")},
                     {QStringLiteral("bad-aliases"), QStringLiteral("INSERT OR REPLACE INTO meta VALUES ('aliases_json', '[]')")},
                     {QStringLiteral("bad-routers"), QStringLiteral("INSERT OR REPLACE INTO meta VALUES ('expected_routers_json', '[\"../bad\"]')")},
                     {QStringLiteral("bad-repo"), QStringLiteral("INSERT OR REPLACE INTO meta VALUES ('upstream_repo', 'bad repo')")},
                     {QStringLiteral("bad-probes"), QStringLiteral("INSERT OR REPLACE INTO meta VALUES ('discover_probes_json', '{}')")},
                     {QStringLiteral("bad-comp"), QStringLiteral("INSERT OR REPLACE INTO meta VALUES ('asset_companions_json', '{\"a\":\"not-list\"}')")},
                     {QStringLiteral("bad-meta-utf8"), QStringLiteral("INSERT OR REPLACE INTO meta VALUES ('pack_name', CAST(X'80' AS TEXT))")},
                 }) {
                const QString badUp = env.path() + "/r28_" + item.first + ".db";
                createSyntheticUpstreamDb(badUp, "pk-" + item.first, "Pack " + item.first, "s1", "T1");
                {
                    const QString cname = "seed_r28_" + item.first;
                    {
                        QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                        db.setDatabaseName(badUp);
                        QVERIFY(db.open());
                        QSqlQuery q(db);
                        for (const QString &stmt : item.second.split(';', Qt::SkipEmptyParts)) {
                            const QString trimmed = stmt.trimmed();
                            if (!trimmed.isEmpty())
                                QVERIFY(q.exec(trimmed));
                        }
                        db.close();
                    }
                    QSqlDatabase::removeDatabase(cname);
                }
                QVERIFY(b.addPack("pk-" + item.first, "Pack " + item.first, "", badUp, env.path() + "/l28_" + item.first + "/local.db", "", "", "", ""));
                QVERIFY(b.selectPack("pk-" + item.first));
                QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());
                QVERIFY(!b.upstreamHealthy());
            }

            const QString goodUp = env.path() + "/r28_upper_sha.db";
            createSyntheticUpstreamDb(goodUp, "pk-upper-sha", "Pack Upper SHA", "s1", "T1");
            {
                const QString cname = "seed_r28_upper_sha";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(goodUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('git_commit', '  ABCDEF0123456789ABCDEF0123456789ABCDEF01  ')"));
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('aliases_json', '{\"a\":\"b\"}')"));
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('asset_companions_json', '{\"x\":[\"y\"]}')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QVERIFY(b.addPack("pk-upper-sha", "Pack Upper SHA", "", goodUp, env.path() + "/l28_upper/local.db", "", "", "", ""));
            QVERIFY(b.selectPack("pk-upper-sha"));
            QVERIFY(b.packStatus().value("upstreamSchemaOk").toBool());
            QVERIFY(b.upstreamHealthy());
            QCOMPARE(b.packStatus().value("gitCommit").toString(), QString("abcdef0123456789abcdef0123456789abcdef01"));
        }
    }

    void round29ConvergenceAndSecurity() {
        // 1. F111: Externally cleared cli_path while idle must be detected before launching CLI.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r29_f111_reg.db";
            const QString loc = env.path() + "/r29_f111_loc/local.db";
            const QString packRoot = env.path() + "/r29_f111_root";
            const QString marker = env.path() + "/r29_cli_ran";
            QString up, cliPath;
            const QString cliScript = QStringLiteral("#!/bin/sh\ntouch '%1'\nexit 0\n").arg(marker);
            createPackRootWithCli(packRoot, "p29cli", "Pack 29 CLI", "p29-skill", "p29cli", cliScript.toUtf8(), &up, &cliPath);

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p29cli", "Pack 29 CLI", "", up, loc, cliPath, "", "", "", packRoot));
            QVERIFY(b.selectPack("p29cli"));
            {
                const QString cname = "clear_cli_idle_r29";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE packs SET cli_path = '' WHERE id = 'p29cli'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            b.runDiscoverSave();
            QTRY_VERIFY(!b.busy());
            QVERIFY(!QFileInfo::exists(marker));
            QVERIFY(b.lastError().contains("cleared") || b.lastError().contains("Missing"));
            QCOMPARE(b.packStatus().value("cliPath").toString(), QString());
        }

        // 2. F117: Registration changes on another pack (upstream_repo) during maintenance on A invalidate B's update cache.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r29_f117_reg.db";
            const QString rootA = env.path() + "/r29_root_a";
            const QString rootB = env.path() + "/r29_root_b";
            QString upA, cliA, upB, cliB;
            createPackRootWithCli(
                rootA, "pack-a", "Pack A", "sk-a", "clia",
                "#!/bin/sh\nsleep 0.25\nprintf '{\"ok\":true,\"update\":{\"state\":\"up-to-date\",\"upstream_repo\":\"owner/repo\",\"remote_head\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}}\\n'\n",
                &upA, &cliA);
            createPackRootWithCli(
                rootB, "pack-b", "Pack B", "sk-b", "clib",
                "#!/bin/sh\nprintf '{\"ok\":true,\"update\":{\"state\":\"update-available\",\"upstream_repo\":\"owner/repo\",\"remote_head\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\"}}\\n'\n",
                &upB, &cliB);
            for (const QString &upP : {upA, upB}) {
                const QString cname = "seed_r29_up_" + QFileInfo(upP).dir().dirName();
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(upP);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('upstream_repo', 'owner/repo')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("pack-a", "Pack A", "", upA, env.path() + "/locA/local.db", cliA, "", "owner/repo", "", rootA));
            QVERIFY(b.addPack("pack-b", "Pack B", "", upB, env.path() + "/locB/local.db", cliB, "", "owner/repo", "", rootB));
            QVERIFY(b.selectPack("pack-b"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("update-available"));

            QVERIFY(b.selectPack("pack-a"));
            b.runCheckUpdates();
            QVERIFY(b.busy());
            QVERIFY(b.selectPack("pack-b"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("update-available"));
            {
                const QString cname = "upd_repo_b_r29";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE packs SET upstream_repo = 'other/repo' WHERE id = 'pack-b'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("upstreamRepo").toString(), QString("other/repo"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));
        }

        // 3. F132 + F116: Malformed local_meta.auto_allocated_ids and invalid active=2 rejected cleanly inside save transaction.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r29_f132_meta_reg.db";
            const QString up = env.path() + "/r29_f132_meta_up.db";
            const QString loc = env.path() + "/r29_f132_meta_loc/local.db";
            createSyntheticUpstreamDb(up, "p29loc", "Pack 29 Loc", "s1", "T1");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p29loc", "Pack 29 Loc", "", up, loc, "", "", "", ""));
            QVERIFY(b.selectPack("p29loc"));
            QCOMPARE(b.saveLocalEntry("e-valid", "device", "Valid", "", "Body", "", "", "", "", true, false), QString("e-valid"));

            auto resetHook = qScopeGuard([] { Backend::setBeforeLocalSaveLockHookForTest(nullptr); });
            Backend::setBeforeLocalSaveLockHookForTest([&loc]() {
                const QString cname = "corrupt_meta_r29";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO local_meta(key, value) VALUES ('auto_allocated_ids', CAST(X'80' AS TEXT))"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            });
            QVERIFY(b.saveLocalEntry("", "device", "Auto Entry", "", "Auto Body", "", "", "", "", true, false).isEmpty());
            QVERIFY(b.lastError().contains("UTF-8"));
            {
                const QString cname = "chk_meta_r29";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT hex(CAST(value AS BLOB)) FROM local_meta WHERE key = 'auto_allocated_ids'") && q.next());
                    QCOMPARE(q.value(0).toString(), QString("80"));
                    QVERIFY(q.exec("DELETE FROM local_meta WHERE key = 'auto_allocated_ids'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            // F116: active = 2 injected before edit transaction fails closed without coercing to 1.
            Backend::setBeforeLocalSaveLockHookForTest([&loc]() {
                const QString cname = "corrupt_act_r29";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE local_entries SET active = 2 WHERE id = 'e-valid'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            });
            QVERIFY(b.saveLocalEntry("e-valid", "device", "New", "", "Body2", "", "", "", "", false, false).isEmpty());
            {
                const QString cname = "chk_act_r29";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT active FROM local_entries WHERE id = 'e-valid'") && q.next());
                    QCOMPARE(q.value(0).toInt(), 2);
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
        }

        // 4. F136: Dirty-editor maintenance completion defers local list reload until edits finish.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r29_f136_reg.db";
            const QString loc = env.path() + "/r29_f136_loc/local.db";
            const QString packRoot = env.path() + "/r29_f136_root";
            QString up, cliPath;
            const QString discScript = QStringLiteral(
                "#!/usr/bin/env python3\n"
                "import os, sqlite3\n"
                "db = os.path.join(os.environ['OPINIONATED_LOCAL_DIR'], 'local.db')\n"
                "c = sqlite3.connect(db)\n"
                "c.execute(\"INSERT INTO local_entries(id,kind,title,summary,body,tags,supersedes,source_slug,relation,created_at,updated_at,active) "
                "VALUES ('dev-discovered','device','Discovered','','Body','device','','','','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z',1)\")\n"
                "rid = c.execute(\"SELECT rowid FROM local_entries WHERE id='dev-discovered'\").fetchone()[0]\n"
                "c.execute(\"INSERT INTO local_fts(rowid,title,summary,supersedes,tags,body,entry_id) VALUES (?,?,?,?,?,?,?)\", "
                "(rid,'Discovered','','','device','Body','dev-discovered'))\n"
                "c.commit()\n");
            createPackRootWithCli(packRoot, "p29disc", "Pack 29 Disc", "p29-disc", "p29disc", discScript.toUtf8(), &up, &cliPath);

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p29disc", "Pack 29 Disc", "", up, loc, cliPath, "", "", "", packRoot));
            QVERIFY(b.selectPack("p29disc"));
            QCOMPARE(b.saveLocalEntry("e-dirty", "override", "Orig", "", "Body", "", "", "", "", true, false), QString("e-dirty"));

            b.setEditorDirty(true);
            b.runDiscoverSave();
            QTRY_VERIFY(!b.busy());
            QVERIFY(b.editorDirty());

            b.setEditorDirty(false);
            bool foundDiscovered = false;
            for (const QVariant &item : b.localItems()) {
                if (item.toMap().value("id").toString() == QString("dev-discovered"))
                    foundDiscovered = true;
            }
            QVERIFY(foundDiscovered);
        }

        // 5. F137 + F129 + F130: Router metadata fallback, NULL skills.description, and blank problem_sources.url.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r29_f137_reg.db";
            const QString up = env.path() + "/r29_f137_up.db";
            const QString loc = env.path() + "/r29_f137_loc/local.db";
            createSyntheticUpstreamDb(up, "p29rtr", "Pack 29 Rtr", "s1", "T1");
            {
                const QString cname = "seed_r29_rtr";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(up);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('expected_routers_json', '[\"missing-router\"]')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p29rtr", "Pack 29 Rtr", "", up, loc, "", "", "", ""));
            {
                const QString cname = "clear_r29_rtr_reg";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE packs SET expected_routers = '' WHERE id = 'p29rtr'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend b2(reg, nullptr, false);
            QVERIFY(b2.selectPack("p29rtr"));
            QCOMPARE(b2.m_activePack.expectedRouters, QString());
            QCOMPARE(b2.packStatus().value("routersExpected").toInt(), 1);
            QCOMPARE(b2.packStatus().value("health").toString(), QString("incomplete-install"));

            for (const auto &item : QList<QPair<QString, QString>>{
                     {QStringLiteral("sk-null-desc"), QStringLiteral("UPDATE skills SET description = NULL WHERE name = 'omarchy'")},
                     {QStringLiteral("src-blank"), QStringLiteral("INSERT INTO problem_sources VALUES (1, '   ')")},
                 }) {
                const QString badUp = env.path() + "/r29_" + item.first + ".db";
                createSyntheticUpstreamDb(badUp, "pk-" + item.first, "Pack " + item.first, "s1", "T1");
                {
                    const QString cname = "seed_r29_" + item.first;
                    {
                        QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                        db.setDatabaseName(badUp);
                        QVERIFY(db.open());
                        QSqlQuery q(db);
                        QVERIFY(q.exec(item.second));
                        db.close();
                    }
                    QSqlDatabase::removeDatabase(cname);
                }
                QVERIFY(b.addPack("pk-" + item.first, "Pack " + item.first, "", badUp, env.path() + "/l29_" + item.first + "/local.db", "", "", "", ""));
                QVERIFY(b.selectPack("pk-" + item.first));
                QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());
                QVERIFY(!b.upstreamHealthy());
            }
        }
    }

    void round30ConvergenceAndSecurity() {
        // 1. F111: Concurrent deregistration during maintenance lock acquisition aborts before launching CLI.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r30_f111_reg.db";
            const QString loc = env.path() + "/r30_f111_loc/local.db";
            const QString packRoot = env.path() + "/r30_f111_root";
            const QString marker = env.path() + "/r30_cli_ran";
            QString up, cliPath;
            const QString cliScript = QStringLiteral("#!/bin/sh\ntouch '%1'\nexit 0\n").arg(marker);
            createPackRootWithCli(packRoot, "p30cli", "Pack 30 CLI", "p30-skill", "p30cli", cliScript.toUtf8(), &up, &cliPath);

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p30cli", "Pack 30 CLI", "", up, loc, cliPath, "", "", "", packRoot));
            QVERIFY(b.selectPack("p30cli"));

            std::thread remover;
            std::atomic<bool> hookRan{false};
            b.setBeforeMaintenanceLockAcquireHookForTest([&]() {
                hookRan.store(true);
                remover = std::thread([reg]() {
                    Backend other(reg, nullptr, false);
                    QVERIFY(other.removePack("p30cli"));
                });
                remover.join();
            });
            auto hookReset = qScopeGuard([&]() {
                Backend::setBeforeMaintenanceLockAcquireHookForTest(nullptr);
            });
            b.runDiscoverSave();
            QVERIFY(hookRan.load());
            QVERIFY(!b.busy());
            QVERIFY(!QFileInfo::exists(marker));
            QVERIFY(b.lastError().contains("no longer registered"));
        }

        // 2. F117 + F139: Mismatched upstream_repo update result is rejected; stale UI removal snapshot refuses replacement registration.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r30_f117_f139_reg.db";
            const QString rootB = env.path() + "/r30_root_b";
            QString upB, cliB;
            createPackRootWithCli(
                rootB, "pack-b", "Pack B", "sk-b", "clib",
                "#!/bin/sh\nprintf '{\"ok\":true,\"update\":{\"state\":\"update-available\",\"upstream_repo\":\"owner/repo\",\"remote_head\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\"}}\\n'\n",
                &upB, &cliB);
            {
                const QString cname = "seed_r30_repo";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(upB);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('upstream_repo', 'owner/repo')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("pack-b", "Pack B", "", upB, env.path() + "/locB1/local.db", cliB, "", "other/repo", "", rootB));
            QVERIFY(b.selectPack("pack-b"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QVERIFY(b.lastError().contains("does not match registered"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));

            const QVariantMap snap = b.packSnapshotForConfirm("pack-b");
            QVERIFY(!snap.isEmpty());
            const QString rootB2 = env.path() + "/r30_root_b2";
            QString upB2, cliB2;
            createPackRootWithCli(
                rootB2, "pack-b", "Pack B Replacement", "sk-b2", "clib2",
                "#!/bin/sh\nexit 0\n",
                &upB2, &cliB2);
            Backend other(reg, nullptr, false);
            QVERIFY(other.addPack("pack-b", "Pack B Replacement", "", upB2, env.path() + "/locB2/local.db", cliB2, "", "", "", rootB2));
            QVERIFY(!b.removePack("pack-b", snap));
            QVERIFY(b.lastError().contains("changed externally"));
            QCOMPARE(b.m_activePack.localDb, QFileInfo(env.path() + "/locB2/local.db").canonicalFilePath().isEmpty()
                         ? (env.path() + "/locB2/local.db")
                         : QFileInfo(env.path() + "/locB2/local.db").canonicalFilePath());
        }

        // 3. F132: Whitespace-only local_meta.auto_allocated_ids is rejected inside write transaction without overwriting.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r30_f132_reg.db";
            const QString up = env.path() + "/r30_f132_up.db";
            const QString loc = env.path() + "/r30_f132_loc/local.db";
            createSyntheticUpstreamDb(up, "p30ws", "Pack 30 WS", "s1", "T1");
            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p30ws", "Pack 30 WS", "", up, loc, "", "", "", ""));
            QVERIFY(b.selectPack("p30ws"));
            QVERIFY(!b.saveLocalEntry("seed-1", "device", "Seed", "S", "Body", "device", "", "", "", true, false).isEmpty());

            Backend::setBeforeLocalSaveLockHookForTest([&]() {
                const QString cname = "inject_ws_auto_ids";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO local_meta(key, value) VALUES ('auto_allocated_ids', '   ')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            });
            auto hookReset = qScopeGuard([]() {
                Backend::setBeforeLocalSaveLockHookForTest(nullptr);
            });
            const QString dupId = b.saveLocalEntry("seed-1", "device", "Dup", "S", "Body2", "device", "", "", "", true, true);
            QCOMPARE(dupId, QString());
            QVERIFY(b.lastError().contains("auto_allocated_ids"));
            {
                const QString cname = "chk_ws_auto_ids";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(loc);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT value FROM local_meta WHERE key = 'auto_allocated_ids'") && q.next());
                    QCOMPARE(q.value(0).toString(), QString("   "));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
        }

        // 4. F140: Failed update checks (nonzero exit and FailedToStart) invalidate previously cached up-to-date state.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r30_f140_reg.db";
            const QString root = env.path() + "/r30_f140_root";
            const QString modeFlag = env.path() + "/r30_mode";
            QVERIFY(write(modeFlag, "ok\n"));
            QString up, cliPath;
            const QByteArray script =
                "#!/bin/sh\n"
                "MODE=$(cat '" + modeFlag.toUtf8() + "' 2>/dev/null || echo ok)\n"
                "if [ \"$MODE\" = \"fail\" ]; then exit 2; fi\n"
                "printf '{\"ok\":true,\"update\":{\"state\":\"up-to-date\",\"remote_head\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}}\\n'\n";
            createPackRootWithCli(root, "p30f140", "Pack 30 F140", "sk30", "cli30", script, &up, &cliPath);

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p30f140", "Pack 30 F140", "", up, env.path() + "/l30f140/local.db", cliPath, "", "", "", root));
            QVERIFY(b.selectPack("p30f140"));

            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("up-to-date"));

            QVERIFY(write(modeFlag, "fail\n"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QVERIFY(b.lastError().contains("exit 2"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));

            // Restore up-to-date, then trigger FailedToStart via missing shebang interpreter.
            QVERIFY(write(modeFlag, "ok\n"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("up-to-date"));

            QVERIFY(write(cliPath, "#!/nonexistent/opinionated-missing-interp-r30\necho nope\n"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QVERIFY(b.lastError().contains("failed to start"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));
        }

        // 5. F130 parity: tab, newline, and NBSP problem_sources.url fail upstreamSchemaOk and degrade health.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r30_f130_reg.db";
            Backend b(reg, nullptr, false);
            int idx = 0;
            for (const QString &badUrl : {QStringLiteral("\t"), QStringLiteral("\n"), QStringLiteral("\u00a0")}) {
                const QString pid = QStringLiteral("p30s-%1").arg(idx++);
                const QString badUp = env.path() + "/" + pid + ".db";
                createSyntheticUpstreamDb(badUp, pid, "Pack " + pid, "s1", "T1");
                {
                    const QString cname = "seed_r30_ws_src_" + pid;
                    {
                        QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                        db.setDatabaseName(badUp);
                        QVERIFY(db.open());
                        QSqlQuery q(db);
                        q.prepare("INSERT INTO problem_sources VALUES (1, ?)");
                        q.addBindValue(badUrl);
                        QVERIFY(q.exec());
                        db.close();
                    }
                    QSqlDatabase::removeDatabase(cname);
                }
                QVERIFY(b.addPack(pid, "Pack " + pid, "", badUp, env.path() + "/l_" + pid + "/local.db", "", "", "", ""));
                QVERIFY(b.selectPack(pid));
                QVERIFY(!b.packStatus().value("upstreamSchemaOk").toBool());
                QVERIFY(!b.upstreamHealthy());
                QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            }
        }
    }

    void round31ConvergenceAndSecurity() {
        // 1. F142: Stale editor for pack A refuses to mutate locA once B claims locA, while unclaimed deferred save succeeds.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r31_f142_reg.db";
            const QString upA = env.path() + "/r31_a_up.db";
            const QString upB = env.path() + "/r31_b_up.db";
            const QString locA = env.path() + "/r31_locA/local.db";
            const QString locA2 = env.path() + "/r31_locA2/local.db";
            createSyntheticUpstreamDb(upA, "pack-a", "Pack A", "s1", "T1");
            createSyntheticUpstreamDb(upB, "pack-b", "Pack B", "s1", "T1");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("pack-a", "Pack A", "", upA, locA, "", "", "", ""));
            QVERIFY(b.selectPack("pack-a"));
            const QString origId = b.saveLocalEntry("e-a1", "device", "Orig", "S", "Body", "device", "", "", "", true, false);
            QCOMPARE(origId, QString("e-a1"));
            const QVariantMap origRev = b.lastSavedLocalRevision();
            QCOMPARE(b.localItems().size(), 1);

            // Case 1a: Move A to locA2 while locA remains unclaimed -> stale deferred save still succeeds.
            Backend otherUnclaimed(reg, nullptr, false);
            QVERIFY(otherUnclaimed.addPack("pack-a", "Pack A", "", upA, locA2, "", "", "", ""));
            const QString unclaimedEdit = b.saveLocalEntryForPack(
                "pack-a", upA, locA, "e-a1", "device", "Orig Updated", "S", "Body 2", "device", "", "", "", false, false, "",
                origRev.value("dbIdentity").toString(), origRev.value("updatedAt").toString(), origRev.value("revisionDigest").toString(), true);
            QCOMPARE(unclaimedEdit, QString("e-a1"));
            const QVariantMap revAfterEdit = b.lastSavedLocalRevision();

            // Case 1b: Now B claims locA in another Backend -> save, setLocalActive, and delete on stale b are all refused.
            Backend otherClaimB(reg, nullptr, false);
            QVERIFY(otherClaimB.addPack("pack-b", "Pack B", "", upB, locA, "", "", "", ""));
            QCOMPARE(b.saveLocalEntryForPack(
                         "pack-a", upA, locA, "e-a1", "device", "Hijack", "S", "Evil", "device", "", "", "", false, false, "",
                         revAfterEdit.value("dbIdentity").toString(), revAfterEdit.value("updatedAt").toString(), revAfterEdit.value("revisionDigest").toString(), true),
                     QString());
            QVERIFY(b.lastError().contains("cross-pack database alias"));
            QVERIFY(!b.setLocalActiveForPack(
                        "pack-a", upA, locA, revAfterEdit.value("dbIdentity").toString(), "e-a1", false,
                        revAfterEdit.value("updatedAt").toString(), revAfterEdit.value("revisionDigest").toString()));
            QVERIFY(!b.deleteLocalEntryForPackVerified(
                        "pack-a", upA, locA, revAfterEdit.value("dbIdentity").toString(),
                        revAfterEdit.value("updatedAt").toString(), revAfterEdit.value("revisionDigest").toString(), "e-a1"));

            // Verify B's locA was not overwritten with "Hijack" and remains active.
            {
                const QString cname = "chk_r31_f142_locA";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(locA);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("SELECT title, body, active FROM local_entries WHERE id = 'e-a1'") && q.next());
                    QCOMPARE(q.value(0).toString(), QString("Orig Updated"));
                    QCOMPARE(q.value(1).toString(), QString("Body 2"));
                    QCOMPARE(q.value(2).toInt(), 1);
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
        }

        // 2. F140 + F117: Synchronous update-check preflight failure clears cached state; mismatched repo_dir is rejected.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r31_f140_f117_reg.db";
            const QString root = env.path() + "/r31_f140_root";
            const QString repo1 = env.path() + "/repo_one";
            const QString repo2 = env.path() + "/repo_two";
            QVERIFY(initMinimalGitRepo(repo1));
            QVERIFY(initMinimalGitRepo(repo2));
            const QString repoFlag = env.path() + "/r31_repo_flag";
            QVERIFY(write(repoFlag, repo2.toUtf8() + "\n"));
            QString up, cliPath;
            const QByteArray script =
                "#!/bin/sh\n"
                "RD=$(cat '" + repoFlag.toUtf8() + "' 2>/dev/null)\n"
                "printf '{\"ok\":true,\"update\":{\"state\":\"up-to-date\",\"upstream_repo\":\"owner/repo\",\"repo_dir\":\"%s\",\"remote_head\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}}\\n' \"$RD\"\n";
            createPackRootWithCli(root, "p31upd", "Pack 31 Upd", "sk31", "cli31", script, &up, &cliPath);
            QVERIFY(write(
                root + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p31upd\",\"build_config\":{\"pack_dir\":\"%1\"}}\n")
                    .arg(repo2)
                    .toUtf8()));
            {
                const QString cname = "seed_r31_up_repo";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(up);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('upstream_repo', 'owner/repo')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p31upd", "Pack 31 Upd", "", up, env.path() + "/l31upd/local.db", cliPath, repo2, "owner/repo", "", root));
            QVERIFY(b.selectPack("p31upd"));

            // Matching repo_dir caches cleanly.
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("up-to-date"));

            // Mismatched repo_dir clears cache and rejects without caching.
            QVERIFY(write(repoFlag, repo1.toUtf8() + "\n"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QVERIFY(b.lastError().contains("repo_dir"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));

            // Re-cache up-to-date, then strip +x -> synchronous preflight failure clears cache!
            QVERIFY(write(repoFlag, repo2.toUtf8() + "\n"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("up-to-date"));

            QVERIFY(QFile::setPermissions(cliPath, QFile::ReadOwner | QFile::WriteOwner));
            b.runCheckUpdates();
            QVERIFY(!b.busy());
            QVERIFY(b.lastError().contains("non-executable"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));
        }

        // 3. F137 + F146: Re-registering the SAME upstream_db path after clearing expected_routers_json to '[]' clears obsolete router list.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r31_f137_reg.db";
            const QString up1 = env.path() + "/r31_up1.db";
            const QString loc = env.path() + "/r31_loc/local.db";
            createSyntheticUpstreamDb(up1, "p31rtr", "Pack 31 Rtr", "s1", "T1");
            {
                const QString cname = "seed_r31_rtr_1";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(up1);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare("INSERT OR REPLACE INTO meta VALUES ('expected_routers_json', '[\"missing-router\"]')");
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p31rtr", "Pack 31 Rtr", "", up1, loc, "", "", "", ""));
            QVERIFY(b.selectPack("p31rtr"));
            QCOMPARE(b.packStatus().value("routersExpected").toInt(), 1);
            QCOMPARE(b.packStatus().value("health").toString(), QString("incomplete-install"));

            {
                const QString cname = "seed_r31_rtr_2";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(up1);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare("INSERT OR REPLACE INTO meta VALUES ('expected_routers_json', '[]')");
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QVERIFY(b.addPack("p31rtr", "Pack 31 Rtr", "", up1, loc, "", "", "", ""));
            QVERIFY(b.selectPack("p31rtr"));
            QCOMPARE(b.m_activePack.expectedRouters, QString());
            QCOMPARE(b.packStatus().value("routersExpected").toInt(), 0);
            QCOMPARE(b.packStatus().value("health").toString(), QString("healthy"));
        }

        // 4. F143: Competing removePack blocks directly inside removePack() on regLock through m_proc.start().
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r31_f143_reg.db";
            const QString loc = env.path() + "/r31_f143_loc/local.db";
            const QString packRoot = env.path() + "/r31_f143_root";
            const QString marker = env.path() + "/r31_f143_marker";
            QString up, cliPath;
            const QString cliScript = QStringLiteral("#!/bin/sh\ntouch '%1'\nexit 0\n").arg(marker);
            createPackRootWithCli(packRoot, "p31lock", "Pack 31 Lock", "p31-skill", "p31lock", cliScript.toUtf8(), &up, &cliPath);

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p31lock", "Pack 31 Lock", "", up, loc, cliPath, "", "", "", packRoot));
            QVERIFY(b.selectPack("p31lock"));

            std::promise<void> workerReadyPromise;
            std::future<void> workerReadyFuture = workerReadyPromise.get_future();
            std::promise<void> startRemovePromise;
            std::future<void> startRemoveFuture = startRemovePromise.get_future();
            std::promise<void> removeReachedLockPromise;
            std::future<void> removeReachedLockFuture = removeReachedLockPromise.get_future();
            std::atomic<bool> startSignaled{false};
            std::atomic<bool> removalDone{false};
            std::atomic<bool> removalSucceeded{false};
            std::atomic<bool> launchHookRan{false};
            std::atomic<bool> reachedLockReady{false};
            std::atomic<bool> afterProcStartHookRan{false};
            std::atomic<bool> blockedBeforeLaunch{false};
            std::atomic<bool> blockedAfterProcStart{false};

            std::thread remover([reg, &workerReadyPromise, &startRemoveFuture, &removeReachedLockPromise, &removalDone, &removalSucceeded]() {
                Backend other(reg, nullptr, false);
                Backend::setBeforeRemovePackLockAcquireHookForTest([&removeReachedLockPromise]() {
                    removeReachedLockPromise.set_value();
                });
                auto rmHookReset = qScopeGuard([]() {
                    Backend::setBeforeRemovePackLockAcquireHookForTest(nullptr);
                });
                workerReadyPromise.set_value();
                startRemoveFuture.wait();
                removalSucceeded.store(other.removePack("p31lock"));
                removalDone.store(true);
            });
            auto workerGuard = qScopeGuard([&]() {
                Backend::setBeforeMaintenanceLaunchHookForTest(nullptr);
                Backend::setAfterMaintenanceProcStartHookForTest(nullptr);
                if (!startSignaled.exchange(true))
                    startRemovePromise.set_value();
                if (remover.joinable())
                    remover.join();
            });
            QCOMPARE(workerReadyFuture.wait_for(std::chrono::seconds(5)), std::future_status::ready);

            std::atomic<bool> flockBusyAfterStart{false};

            b.setBeforeMaintenanceLaunchHookForTest([&]() {
                launchHookRan.store(true);
                if (!startSignaled.exchange(true))
                    startRemovePromise.set_value();
                const bool reached = (removeReachedLockFuture.wait_for(std::chrono::seconds(5)) == std::future_status::ready);
                reachedLockReady.store(reached);
                blockedBeforeLaunch.store(!removalDone.load());
            });
            Backend::setAfterMaintenanceProcStartHookForTest([&]() {
                afterProcStartHookRan.store(true);
                const QByteArray lockBa = QFile::encodeName(reg + QStringLiteral(".lock"));
                const int probeFd = ::open(lockBa.constData(), O_RDWR | O_CLOEXEC);
                if (probeFd >= 0) {
                    errno = 0;
                    const int rc = ::flock(probeFd, LOCK_EX | LOCK_NB);
                    const int err = errno;
                    if (rc != 0 && (err == EWOULDBLOCK || err == EAGAIN))
                        flockBusyAfterStart.store(true);
                    else if (rc == 0)
                        ::flock(probeFd, LOCK_UN);
                    ::close(probeFd);
                }
                blockedAfterProcStart.store(!removalDone.load());
            });

            b.runDiscoverSave();
            if (!startSignaled.exchange(true))
                startRemovePromise.set_value();
            remover.join();
            QTRY_VERIFY(!b.busy());

            QVERIFY(launchHookRan.load());
            QVERIFY(reachedLockReady.load());
            QVERIFY(blockedBeforeLaunch.load());
            QVERIFY(afterProcStartHookRan.load());
            QVERIFY(flockBusyAfterStart.load());
            QVERIFY(blockedAfterProcStart.load());
            QVERIFY(removalDone.load());
            QVERIFY(removalSucceeded.load());
            QVERIFY(QFileInfo::exists(marker));
        }

        // 5. Re-entrant lock regression: addPack and removePack opening a pre-existing local.db must not self-deadlock on regLock.
        {
            IsolatedEnvGuard env(false);
            const QString regSeed = env.path() + "/r31_reentrant_seed.db";
            const QString reg = env.path() + "/r31_reentrant_reg.db";
            const QString upA = env.path() + "/r31_reent_a_up.db";
            const QString upB = env.path() + "/r31_reent_b_up.db";
            const QString locA = env.path() + "/r31_reent_locA/local.db";
            const QString locB = env.path() + "/r31_reent_locB/local.db";
            createSyntheticUpstreamDb(upA, "pack-a", "Pack A", "s1", "T1");
            createSyntheticUpstreamDb(upB, "pack-b", "Pack B", "s1", "T1");
            {
                Backend seeder(regSeed, nullptr, false);
                QVERIFY(seeder.addPack("pack-a", "Pack A", "", upA, locA, "", "", "", ""));
                QVERIFY(seeder.selectPack("pack-a"));
                QVERIFY(!seeder.saveLocalEntry("reent-1", "device", "Seed", "S", "Body", "device", "", "", "", true, false).isEmpty());
            }

            Backend b(reg, nullptr, false);
            QElapsedTimer timer;
            timer.start();
            QVERIFY(b.addPack("pack-a", "Pack A", "", upA, locA, "", "", "", ""));
            QVERIFY(timer.elapsed() < 2000);
            QCOMPARE(b.lastError(), QString());
            QVERIFY(b.packStatus().value("localIntegrityOk").toBool());
            QCOMPARE(b.localItems().size(), 1);

            QVERIFY(b.addPack("pack-b", "Pack B", "", upB, locB, "", "", "", ""));
            QVERIFY(b.selectPack("pack-b"));
            timer.restart();
            QVERIFY(b.removePack("pack-b"));
            QVERIFY(timer.elapsed() < 2000);
            QCOMPARE(b.activePackId(), QString("pack-a"));
            QCOMPARE(b.lastError(), QString());
            QVERIFY(b.packStatus().value("localIntegrityOk").toBool());
        }
    }

    void round32ConvergenceAndSecurity() {
        // 1. F142: Stale new-entry draft for pack A cannot initialize A's newly registered upstream_db as local.db.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r32_f142_reg.db";
            const QString upA1 = env.path() + "/r32_f142_up1.db";
            const QString locA2 = env.path() + "/r32_f142_loc2/local.db";
            const QString locTarget = env.path() + "/r32_f142_target/local.db";
            QVERIFY(QDir().mkpath(QFileInfo(locTarget).path()));
            createSyntheticUpstreamDb(upA1, "p32swap", "Pack 32 Swap", "s1", "T1");

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p32swap", "Pack 32 Swap", "", upA1, locTarget, "", "", "", ""));
            QVERIFY(b.selectPack("p32swap"));
            const QString draftDbId = b.captureLocalDbIdentityForDraft();
            QCOMPARE(draftDbId, QString("__ABSENT__"));

            // Externally re-register SAME pack id 'p32swap' using locTarget as upstream_db and locA2 as local_db
            // before locTarget exists on disk.
            {
                Backend other(reg, nullptr, false);
                QVERIFY(other.addPack("p32swap", "Pack 32 Swap", "", locTarget, locA2, "", "", "", ""));
            }

            // Saving stale draft must be refused by verifyLiveCrossPackOwnershipLocked even though pack_id matches,
            // and must not create locTarget on disk.
            const QString res = b.saveLocalEntryForPack(
                "p32swap", upA1, locTarget, "stale-swap", "device", "Title", "Sym", "Fix", "host", "", "", "",
                true, false, "", draftDbId, "", "", true);
            QCOMPARE(res, QString());
            QVERIFY2(b.lastError().contains("upstream_db"), qPrintable(b.lastError()));
            QVERIFY(!QFileInfo::exists(locTarget));
        }

        // 2. F117: runApplyUpdate(true) and runApplyUpdate(false) refuse before launch when manifest checkout mismatches registered repoDir.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r32_f117_reg.db";
            const QString loc = env.path() + "/r32_f117_loc/local.db";
            const QString packRoot = env.path() + "/r32_f117_root";
            const QString repoA = env.path() + "/r32_repoA";
            const QString repoB = env.path() + "/r32_repoB";
            const QString marker = env.path() + "/r32_f117_marker";
            QVERIFY(initMinimalGitRepo(repoA));
            QVERIFY(initMinimalGitRepo(repoB));

            QString up, cliPath;
            const QString cliScript = QStringLiteral("#!/bin/sh\ntouch '%1'\nexit 0\n").arg(marker);
            createPackRootWithCli(packRoot, "p32upd", "Pack 32 Upd", "p32-sk", "p32cli", cliScript.toUtf8(), &up, &cliPath);

            // Seed manifest with build_config.pack_dir pointing to repoB while registered repoDir is repoA.
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p32upd\",\"build_config\":{\"pack_dir\":\"%1\"}}\n")
                    .arg(repoB)
                    .toUtf8()));

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p32upd", "Pack 32 Upd", "", up, loc, cliPath, repoA, "", "", packRoot));
            QVERIFY(b.selectPack("p32upd"));

            b.runApplyUpdate(true);
            QVERIFY(!b.busy());
            QVERIFY(b.lastError().contains("repo_dir"));
            QVERIFY(!QFileInfo::exists(marker));

            b.runApplyUpdate(false);
            QVERIFY(!b.busy());
            QVERIFY(b.lastError().contains("repo_dir"));
            QVERIFY(!QFileInfo::exists(marker));

            // Updating manifest build_config.pack_dir to match repoA allows rebuild launch.
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p32upd\",\"build_config\":{\"pack_dir\":\"%1\"}}\n")
                    .arg(repoA)
                    .toUtf8()));
            b.runApplyUpdate(false);
            QTRY_VERIFY(!b.busy());
            QVERIFY(QFileInfo::exists(marker));
        }

        // 3. F140: runCheckUpdates on externally removed pack A clears A's cache without clearing fallback pack B's cache.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r32_f140_reg.db";
            const QString locA = env.path() + "/r32_f140_locA/local.db";
            const QString locB = env.path() + "/r32_f140_locB/local.db";
            const QString rootA = env.path() + "/r32_f140_rootA";
            const QString rootB = env.path() + "/r32_f140_rootB";
            QString upA, cliA, upB, cliB;
            const QByteArray scriptA = R"(#!/bin/sh
echo '{"pack_id":"p32a","upstream":{"upstream_repo":""},"update":{"state":"up-to-date","upstream_repo":""}}'
)";
            const QByteArray scriptB = R"(#!/bin/sh
echo '{"pack_id":"p32b","upstream":{"upstream_repo":""},"update":{"state":"up-to-date","upstream_repo":""}}'
)";
            createPackRootWithCli(rootA, "p32a", "Pack 32 A", "sk32a", "cli32a", scriptA, &upA, &cliA);
            createPackRootWithCli(rootB, "p32b", "Pack 32 B", "sk32b", "cli32b", scriptB, &upB, &cliB);

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p32a", "Pack 32 A", "", upA, locA, cliA, "", "", "", rootA));
            QVERIFY(b.addPack("p32b", "Pack 32 B", "", upB, locB, cliB, "", "", "", rootB));

            QVERIFY(b.selectPack("p32b"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("up-to-date"));

            QVERIFY(b.selectPack("p32a"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("up-to-date"));

            {
                Backend other(reg, nullptr, false);
                QVERIFY(other.removePack("p32a"));
            }

            b.runCheckUpdates();
            QVERIFY(!b.busy());
            QCOMPARE(b.activePackId(), QString("p32b"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("up-to-date"));
            QVERIFY(!b.m_cachedUpdateByPack.contains("p32a"));
        }

        // 4. F144: Manual addPack with empty upstreamRepo populates from validated upstream.db meta['upstream_repo'].
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r32_f144_reg.db";
            const QString loc = env.path() + "/r32_f144_loc/local.db";
            const QString packRoot = env.path() + "/r32_f144_root";
            QString up, cliPath;
            const QByteArray cliScript = R"(#!/bin/sh
echo '{"pack_id":"p32repo","upstream":{"upstream_repo":"acme/r32-pack"},"update":{"state":"up-to-date","upstream_repo":"acme/r32-pack"}}'
)";
            createPackRootWithCli(packRoot, "p32repo", "Pack 32 Repo", "sk32repo", "cli32repo", cliScript, &up, &cliPath);
            {
                const QString cname = "seed_r32_f144";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(up);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("INSERT OR REPLACE INTO meta VALUES ('upstream_repo', 'acme/r32-pack')"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p32repo", "Pack 32 Repo", "", up, loc, cliPath, "", "", "", packRoot));
            QVERIFY(b.selectPack("p32repo"));
            QCOMPARE(b.m_activePack.upstreamRepo, QString("acme/r32-pack"));

            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.lastError(), QString());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("up-to-date"));
        }
    }

    void round33ConvergenceAndSecurity() {
        auto runGitCmd = [](const QString &repoDir, const QStringList &args) {
            QProcess gp;
            QProcessEnvironment ge = QProcessEnvironment::systemEnvironment();
            sanitizeGitTestEnv(ge);
            gp.setProcessEnvironment(ge);
            QStringList fullArgs = {QStringLiteral("-C"), repoDir};
            fullArgs << args;
            gp.start(QStringLiteral("git"), fullArgs);
            QVERIFY(gp.waitForFinished(5000));
            QCOMPARE(gp.exitCode(), 0);
        };
        auto initGitRepo = [&](const QString &repoDir) {
            QVERIFY(QDir().mkpath(repoDir));
            runGitCmd(repoDir, {"init"});
            runGitCmd(repoDir, {"config", "user.email", "test@example.invalid"});
            runGitCmd(repoDir, {"config", "user.name", "Test"});
            QVERIFY(write(repoDir + "/README.md", "seed\n"));
            runGitCmd(repoDir, {"add", "README.md"});
            runGitCmd(repoDir, {"commit", "-m", "init"});
        };

        // 1. F142: Symlinked ancestor + absent parent directory still blocks aliasing stale draft with live upstream_db.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r33_f142_reg.db";
            const QString realDir = env.path() + "/r33_real";
            const QString aliasDir = env.path() + "/r33_alias";
            const QString upA1 = env.path() + "/r33_upA1.db";
            const QString locA2 = env.path() + "/r33_locA2/local.db";
            QVERIFY(QDir().mkpath(realDir));
            QVERIFY(QFile::link(realDir, aliasDir));
            createSyntheticUpstreamDb(upA1, "p33sym", "Pack 33 Sym", "s1", "T1");

            // Notice realDir/new does NOT exist yet when opening draft on realDir/new/local.db
            // or re-registering upstream_db at aliasDir/new/local.db.
            const QString locRealAbsentParent = realDir + "/new/local.db";
            const QString upAliasAbsentParent = aliasDir + "/new/local.db";
            QVERIFY(!QFileInfo::exists(realDir + "/new"));

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p33sym", "Pack 33 Sym", "", upA1, locRealAbsentParent, "", "", "", ""));
            QVERIFY(b.selectPack("p33sym"));
            const QString draftDbId = b.captureLocalDbIdentityForDraft();
            QCOMPARE(draftDbId, QString("__ABSENT__"));

            {
                Backend other(reg, nullptr, false);
                QVERIFY(other.addPack("p33sym", "Pack 33 Sym", "", upAliasAbsentParent, locA2, "", "", "", ""));
            }

            const QString res = b.saveLocalEntryForPack(
                "p33sym", upA1, locRealAbsentParent, "sym-stale", "device", "Title", "Sym", "Fix", "host", "", "", "",
                true, false, "", draftDbId, "", "", true);
            QCOMPARE(res, QString());
            QVERIFY2(b.lastError().contains("upstream_db"), qPrintable(b.lastError()));
            QVERIFY(!QFileInfo::exists(locRealAbsentParent));
        }

        // 2. F117: detectGitTopDir resolves via git rev-parse with sanitized env & strips GIT_DIR/GIT_WORK_TREE from CLI.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r33_f117_reg.db";
            const QString loc = env.path() + "/r33_f117_loc/local.db";
            const QString repoA = env.path() + "/r33_repoA";
            const QString repoB = env.path() + "/r33_repoB";
            const QString packRoot = repoA + "/rendered";
            const QString envLog = env.path() + "/r33_f117_env.log";
            initGitRepo(repoA);
            initGitRepo(repoB);
            QVERIFY(QDir().mkpath(repoA + "/src_pack"));

            QString up, cliPath;
            const QString cliScript = QStringLiteral(
                "#!/bin/sh\n"
                "printf 'GIT_DIR=%s|GIT_WORK_TREE=%s|TOP=%s\\n' \"${GIT_DIR:-}\" \"${GIT_WORK_TREE:-}\" \"$(git -C '%1' rev-parse --show-toplevel)\" > '%2'\n"
                "exit 0\n")
                .arg(repoA, envLog);
            createPackRootWithCli(packRoot, "p33git", "Pack 33 Git", "p33-sk", "p33cli", cliScript.toUtf8(), &up, &cliPath);
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p33git\",\"build_config\":{\"pack_dir\":\"%1/src_pack\"}}\n")
                    .arg(repoA)
                    .toUtf8()));

            const bool hadGitDir = qEnvironmentVariableIsSet("GIT_DIR");
            const QByteArray oldGitDir = qgetenv("GIT_DIR");
            const bool hadWorkTree = qEnvironmentVariableIsSet("GIT_WORK_TREE");
            const QByteArray oldWorkTree = qgetenv("GIT_WORK_TREE");
            auto gitEnvGuard = qScopeGuard([&]() {
                if (hadGitDir) qputenv("GIT_DIR", oldGitDir);
                else qunsetenv("GIT_DIR");
                if (hadWorkTree) qputenv("GIT_WORK_TREE", oldWorkTree);
                else qunsetenv("GIT_WORK_TREE");
            });
            qputenv("GIT_DIR", (repoB + "/.git").toUtf8());
            qputenv("GIT_WORK_TREE", repoB.toUtf8());

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p33git", "Pack 33 Git", "", up, loc, cliPath, repoA, "", "", packRoot));
            QVERIFY(b.selectPack("p33git"));

            b.runApplyUpdate(false);
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.lastError(), QString());
            QFile ef(envLog);
            QVERIFY(ef.open(QIODevice::ReadOnly));
            const QString logStr = QString::fromUtf8(ef.readAll());
            QVERIFY2(logStr.contains("GIT_DIR=|GIT_WORK_TREE=|TOP=" + QFileInfo(repoA).canonicalFilePath()), qPrintable(logStr));

            // Pointing manifest pack_dir to repoB must refuse before launch even with matching GIT_* overrides in parent env.
            QVERIFY(QDir().mkpath(repoB + "/src_pack"));
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p33git\",\"build_config\":{\"pack_dir\":\"%1/src_pack\"}}\n")
                    .arg(repoB)
                    .toUtf8()));
            QVERIFY(QFile::remove(envLog));
            b.runApplyUpdate(false);
            QVERIFY(!b.busy());
            QVERIFY(b.lastError().contains("repo_dir"));
            QVERIFY(!QFileInfo::exists(envLog));
        }

        // 3. F144: Manual addPack with absent upstream.db & empty upstreamRepo recovers upstream_repo from verified build_config.pack_path.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r33_f144_reg.db";
            const QString loc = env.path() + "/r33_f144_loc/local.db";
            const QString packRoot = env.path() + "/r33_f144_root";
            const QString packJson = env.path() + "/r33_f144_pack.json";
            QVERIFY(write(
                packJson,
                "{\"pack_id\":\"p33abs\",\"skill_name\":\"sk33abs\",\"cli_name\":\"cli33abs\",\"upstream_repo\":\"acme/r33-absent\"}\n"));

            QString up, cliPath;
            const QByteArray cliScript =
                "#!/bin/sh\n"
                "echo '{\"pack_id\":\"p33abs\",\"upstream\":{\"upstream_repo\":\"acme/r33-absent\"},\"update\":{\"state\":\"rebuild-needed\",\"upstream_repo\":\"acme/r33-absent\"}}'\n";
            createPackRootWithCli(packRoot, "p33abs", "Pack 33 Abs", "sk33abs", "cli33abs", cliScript, &up, &cliPath);
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"build_config\":{\"pack_path\":\"%1\"}}\n").arg(packJson).toUtf8()));
            QVERIFY(QFile::remove(up));

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p33abs", "Pack 33 Abs", "", up, loc, cliPath, "", "", "", packRoot));
            QVERIFY(b.selectPack("p33abs"));
            QCOMPARE(b.m_activePack.upstreamRepo, QString("acme/r33-absent"));

            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.lastError(), QString());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("rebuild-needed"));
        }

        // 4. F147: Manual re-registration with empty repoDir preserves registered checkout protection.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r33_f147_reg.db";
            const QString loc = env.path() + "/r33_f147_loc/local.db";
            const QString repoA = env.path() + "/r33_147_repoA";
            const QString repoB = env.path() + "/r33_147_repoB";
            const QString packRoot = env.path() + "/r33_147_root";
            const QString marker = env.path() + "/r33_147_marker";
            QVERIFY(initMinimalGitRepo(repoA));
            QVERIFY(initMinimalGitRepo(repoB));

            QString up, cliPath;
            const QString cliScript = QStringLiteral("#!/bin/sh\ntouch '%1'\nexit 0\n").arg(marker);
            createPackRootWithCli(packRoot, "p33rereg", "Pack 33 Rereg", "sk33rereg", "cli33rereg", cliScript.toUtf8(), &up, &cliPath);
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p33rereg\",\"build_config\":{\"pack_dir\":\"%1\"}}\n")
                    .arg(repoA)
                    .toUtf8()));

            const QString expectedRepoA = QDir::cleanPath(QFileInfo(repoA).absoluteFilePath());
            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p33rereg", "Pack 33 Rereg", "", up, loc, cliPath, repoA, "", "", packRoot));
            QVERIFY(b.selectPack("p33rereg"));
            QCOMPARE(b.m_activePack.repoDir, expectedRepoA);

            // Simulate Main.qml Add/Register dialog submitting empty repoDir on existing pack.
            QVERIFY(b.addPack("p33rereg", "Pack 33 Rereg", "", up, loc, cliPath, "", "", ""));
            QVERIFY(b.selectPack("p33rereg"));
            QCOMPARE(b.m_activePack.repoDir, expectedRepoA);

            // Tampering manifest pack_dir to repoB is still refused.
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p33rereg\",\"build_config\":{\"pack_dir\":\"%1\"}}\n")
                    .arg(repoB)
                    .toUtf8()));
            b.runApplyUpdate(true);
            QVERIFY(!b.busy());
            QVERIFY(b.lastError().contains("repo_dir"));
            QVERIFY(!QFileInfo::exists(marker));
        }

        // 5. F149: Failed rebuild (after pull) invalidates stale update-available cache.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r33_f149_reg.db";
            const QString loc = env.path() + "/r33_f149_loc/local.db";
            const QString packRoot = env.path() + "/r33_149_root";
            QString up, cliPath;
            const QByteArray cliScript =
                "#!/bin/sh\n"
                "if [ \"$1\" = \"status\" ]; then\n"
                "  echo '{\"pack_id\":\"p33fail\",\"upstream\":{\"upstream_repo\":\"acme/p33\"},\"update\":{\"state\":\"update-available\",\"upstream_repo\":\"acme/p33\"}}'\n"
                "  exit 0\n"
                "fi\n"
                "echo 'builder failed after pull' >&2\n"
                "exit 1\n";
            createPackRootWithCli(packRoot, "p33fail", "Pack 33 Fail", "sk33fail", "cli33fail", cliScript, &up, &cliPath);
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                "{\"schema_version\":1,\"pack_id\":\"p33fail\",\"build_config\":{\"pack\":{\"pack_id\":\"p33fail\",\"skill_name\":\"sk33fail\",\"cli_name\":\"cli33fail\",\"upstream_repo\":\"acme/p33\"}}}\n"));

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p33fail", "Pack 33 Fail", "", up, loc, cliPath, "", "acme/p33", "", packRoot));
            QVERIFY(b.selectPack("p33fail"));

            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("update-available"));
            QVERIFY(b.m_cachedUpdateByPack.contains("p33fail"));

            b.runApplyUpdate(true);
            QTRY_VERIFY(!b.busy());
            QVERIFY(!b.lastError().isEmpty());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));
            QVERIFY(!b.m_cachedUpdateByPack.contains("p33fail"));
        }
    }

    void round34ConvergenceAndSecurity() {
        auto runGitCmd = [](const QString &repoDir, const QStringList &args) {
            QProcess gp;
            QProcessEnvironment ge = QProcessEnvironment::systemEnvironment();
            sanitizeGitTestEnv(ge);
            gp.setProcessEnvironment(ge);
            QStringList fullArgs = {QStringLiteral("-C"), repoDir};
            fullArgs << args;
            gp.start(QStringLiteral("git"), fullArgs);
            QVERIFY(gp.waitForFinished(5000));
            QCOMPARE(gp.exitCode(), 0);
        };
        auto initGitRepo = [&](const QString &repoDir) {
            QVERIFY(QDir().mkpath(repoDir));
            runGitCmd(repoDir, {"init"});
            runGitCmd(repoDir, {"config", "user.email", "test@example.invalid"});
            runGitCmd(repoDir, {"config", "user.name", "Test"});
            QVERIFY(write(repoDir + "/README.md", "seed\n"));
            runGitCmd(repoDir, {"add", "README.md"});
            runGitCmd(repoDir, {"commit", "-m", "init"});
        };

        // 1. F142: Dangling symlink /alias -> /real/new (where /real/new does not exist yet) still blocks upstream alias.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r34_f142_reg.db";
            const QString realTarget = env.path() + "/r34_real_new";
            const QString aliasSym = env.path() + "/r34_alias";
            const QString upA1 = env.path() + "/r34_upA1.db";
            const QString locA2 = env.path() + "/r34_locA2/local.db";
            QVERIFY(QFile::link(realTarget, aliasSym));
            QVERIFY(!QFileInfo::exists(realTarget));
            createSyntheticUpstreamDb(upA1, "p34dang", "Pack 34 Dang", "s1", "T1");

            const QString locTarget = realTarget + "/local.db";
            const QString upAliasTarget = aliasSym + "/local.db";
            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p34dang", "Pack 34 Dang", "", upA1, locTarget, "", "", "", ""));
            QVERIFY(b.selectPack("p34dang"));
            const QString draftDbId = b.captureLocalDbIdentityForDraft();
            QCOMPARE(draftDbId, QString("__ABSENT__"));

            {
                Backend other(reg, nullptr, false);
                QVERIFY(other.addPack("p34dang", "Pack 34 Dang", "", upAliasTarget, locA2, "", "", "", ""));
            }

            const QString res = b.saveLocalEntryForPack(
                "p34dang", upA1, locTarget, "dang-stale", "device", "Title", "Sym", "Fix", "host", "", "", "",
                true, false, "", draftDbId, "", "", true);
            QCOMPARE(res, QString());
            QVERIFY2(b.lastError().contains("upstream_db"), qPrintable(b.lastError()));
            QVERIFY(!QFileInfo::exists(locTarget));
        }

        // 2. F117: Broken .git file in pack_dir ancestor checkout A does not defeat Core fallback to checkout B.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r34_f117_reg.db";
            const QString loc = env.path() + "/r34_f117_loc/local.db";
            const QString repoA = env.path() + "/r34_broken_A";
            const QString subA = repoA + "/sub/pack_src";
            const QString repoB = env.path() + "/r34_real_B";
            const QString packRoot = repoB + "/rendered";
            const QString marker = env.path() + "/r34_f117_marker";
            QVERIFY(QDir().mkpath(subA));
            QVERIFY(write(repoA + "/.git", "gitdir: /nonexistent-r34-gitdir\n"));
            initGitRepo(repoB);

            QString up, cliPath;
            const QString cliScript = QStringLiteral("#!/bin/sh\ntouch '%1'\nexit 0\n").arg(marker);
            createPackRootWithCli(packRoot, "p34brk", "Pack 34 Brk", "sk34brk", "cli34brk", cliScript.toUtf8(), &up, &cliPath);
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p34brk\",\"build_config\":{\"pack_dir\":\"%1\"}}\n")
                    .arg(subA)
                    .toUtf8()));

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p34brk", "Pack 34 Brk", "", up, loc, cliPath, repoA, "", "", packRoot));
            QVERIFY(b.selectPack("p34brk"));

            b.runApplyUpdate(true);
            QVERIFY(!b.busy());
            QVERIFY(b.lastError().contains("repo_dir"));
            QVERIFY(!QFileInfo::exists(marker));

            b.runApplyUpdate(false);
            QVERIFY(!b.busy());
            QVERIFY(b.lastError().contains("repo_dir"));
            QVERIFY(!QFileInfo::exists(marker));
        }

        // 3. F147: Legacy SQLite row with empty pack_root preserves repoDir across re-registration even if manifest changed.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r34_f147_reg.db";
            const QString loc = env.path() + "/r34_f147_loc/local.db";
            const QString repoA = env.path() + "/r34_147_A";
            const QString repoB = env.path() + "/r34_147_B";
            const QString packRoot = env.path() + "/r34_147_root";
            const QString marker = env.path() + "/r34_147_marker";
            initGitRepo(repoA);
            initGitRepo(repoB);

            QString up, cliPath;
            const QString cliScript = QStringLiteral("#!/bin/sh\ntouch '%1'\nexit 0\n").arg(marker);
            createPackRootWithCli(packRoot, "p34leg", "Pack 34 Leg", "sk34leg", "cli34leg", cliScript.toUtf8(), &up, &cliPath);
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p34leg\",\"build_config\":{\"pack_dir\":\"%1\"}}\n")
                    .arg(repoA)
                    .toUtf8()));

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p34leg", "Pack 34 Leg", "", up, loc, cliPath, repoA, "", "", packRoot));
            {
                const QString cname = "clear_pack_root_r34";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(reg);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE packs SET pack_root = '' WHERE id = 'p34leg'"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            // Tamper manifest checkout A -> B before re-registering with empty repoDir/packRoot (legacy row scenario).
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p34leg\",\"build_config\":{\"pack_dir\":\"%1\"}}\n")
                    .arg(repoB)
                    .toUtf8()));

            QVERIFY(b.addPack("p34leg", "Pack 34 Leg", "", up, loc, cliPath, "", "", ""));
            QVERIFY(b.selectPack("p34leg"));
            QCOMPARE(b.m_activePack.repoDir, QFileInfo(repoA).canonicalFilePath());

            b.runApplyUpdate(true);
            QVERIFY(!b.busy());
            QVERIFY(b.lastError().contains("repo_dir"));
            QVERIFY(!QFileInfo::exists(marker));
        }

        // 4. F149: Rebuilding pack A invalidates stale cached update state on sibling pack B sharing the same repoDir.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r34_f149_reg.db";
            const QString sharedRepo = env.path() + "/r34_shared_repo";
            initGitRepo(sharedRepo);

            const QString canonShared = QFileInfo(sharedRepo).canonicalFilePath();
            QString upA, cliA, upB, cliB;
            const QByteArray scriptA = QStringLiteral(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"status\" ]; then\n"
                "  echo '{\"pack_id\":\"p34a\",\"upstream\":{\"upstream_repo\":\"acme/p34\"},\"update\":{\"state\":\"update-available\",\"upstream_repo\":\"acme/p34\",\"repo_dir\":\"%1\"}}'\n"
                "  exit 0\n"
                "fi\n"
                "echo 'builder failed' >&2\n"
                "exit 1\n").arg(canonShared).toUtf8();
            const QByteArray scriptB = QStringLiteral(
                "#!/bin/sh\n"
                "echo '{\"pack_id\":\"p34b\",\"upstream\":{\"upstream_repo\":\"\"},\"update\":{\"state\":\"update-available\",\"upstream_repo\":\"\",\"repo_dir\":\"%1\"}}'\n")
                .arg(canonShared).toUtf8();
            createPackRootWithCli(sharedRepo + "/rootA", "p34a", "Pack 34 A", "sk34a", "cli34a", scriptA, &upA, &cliA);
            createPackRootWithCli(sharedRepo + "/rootB", "p34b", "Pack 34 B", "sk34b", "cli34b", scriptB, &upB, &cliB);
            QVERIFY(write(
                sharedRepo + "/rootA/.skillpack-manifest.json",
                "{\"schema_version\":1,\"pack_id\":\"p34a\",\"build_config\":{\"pack\":{\"pack_id\":\"p34a\",\"skill_name\":\"sk34a\",\"cli_name\":\"cli34a\",\"upstream_repo\":\"acme/p34\"}}}\n"));

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p34a", "Pack 34 A", "", upA, env.path() + "/locA/local.db", cliA, sharedRepo, "acme/p34", "", sharedRepo + "/rootA"));
            QVERIFY(b.addPack("p34b", "Pack 34 B", "", upB, env.path() + "/locB/local.db", cliB, sharedRepo, "", "", sharedRepo + "/rootB"));

            QVERIFY(b.selectPack("p34b"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("update-available"));
            QVERIFY(b.m_cachedUpdateByPack.contains("p34b"));

            QVERIFY(b.selectPack("p34a"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("update-available"));

            b.runApplyUpdate(true);
            QTRY_VERIFY(!b.busy());
            QVERIFY(!b.m_cachedUpdateByPack.contains("p34a"));
            QVERIFY(!b.m_cachedUpdateByPack.contains("p34b"));

            QVERIFY(b.selectPack("p34b"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));
        }
    }

    void round35ConvergenceAndSecurity() {
        auto runGitCmd = [](const QString &repoDir, const QStringList &args) {
            QProcess gp;
            QProcessEnvironment ge = QProcessEnvironment::systemEnvironment();
            sanitizeGitTestEnv(ge);
            gp.setProcessEnvironment(ge);
            QStringList fullArgs = {QStringLiteral("-C"), repoDir};
            fullArgs << args;
            gp.start(QStringLiteral("git"), fullArgs);
            QVERIFY(gp.waitForFinished(5000));
            QCOMPARE(gp.exitCode(), 0);
        };
        auto initGitRepo = [&](const QString &repoDir) {
            QVERIFY(QDir().mkpath(repoDir));
            runGitCmd(repoDir, {"init"});
            runGitCmd(repoDir, {"config", "user.email", "test@example.invalid"});
            runGitCmd(repoDir, {"config", "user.name", "Test"});
            QVERIFY(write(repoDir + "/README.md", "seed\n"));
            runGitCmd(repoDir, {"add", "README.md"});
            runGitCmd(repoDir, {"commit", "-m", "init"});
        };

        // 1. F117: Git discovery timeout fails closed on runApplyUpdate instead of falling back.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r35_f117_reg.db";
            const QString loc = env.path() + "/r35_f117_loc/local.db";
            const QString repoA = env.path() + "/r35_f117_repoA";
            const QString packRoot = env.path() + "/r35_f117_root";
            const QString marker = env.path() + "/r35_f117_marker";
            initGitRepo(repoA);

            QString up, cliPath;
            const QString cliScript = QStringLiteral("#!/bin/sh\ntouch '%1'\nexit 0\n").arg(marker);
            createPackRootWithCli(packRoot, "p35to", "Pack 35 Timeout", "sk35to", "cli35to", cliScript.toUtf8(), &up, &cliPath);
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p35to\",\"build_config\":{\"pack_dir\":\"%1\"}}\n")
                    .arg(repoA)
                    .toUtf8()));

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p35to", "Pack 35 Timeout", "", up, loc, cliPath, repoA, "", "", packRoot));
            QVERIFY(b.selectPack("p35to"));

            auto resetTimeout = qScopeGuard([] { Backend::setForceGitTopDirTimeoutForTest(false); });
            Backend::setForceGitTopDirTimeoutForTest(true);
            b.runApplyUpdate(true);
            QVERIFY(!b.busy());
            QVERIFY2(b.lastError().contains("timed out"), qPrintable(b.lastError()));
            QVERIFY(!QFileInfo::exists(marker));
            Backend::setForceGitTopDirTimeoutForTest(false);

            // Clearing forced timeout allows launch to proceed normally.
            b.runApplyUpdate(false);
            QTRY_VERIFY(!b.busy());
            QVERIFY(QFileInfo::exists(marker));
        }

        // 2. F152: runApplyUpdate refuses both pullFirst=true and pullFirst=false when verified upstream_repo mismatches registration.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r35_f152_reg.db";
            const QString loc = env.path() + "/r35_f152_loc/local.db";
            const QString repoA = env.path() + "/r35_f152_repoA";
            const QString packRoot = env.path() + "/r35_f152_root";
            const QString marker = env.path() + "/r35_f152_marker";
            initGitRepo(repoA);

            QString up, cliPath;
            const QString cliScript = QStringLiteral("#!/bin/sh\ntouch '%1'\nexit 0\n").arg(marker);
            createPackRootWithCli(packRoot, "p35ur", "Pack 35 UR", "sk35ur", "cli35ur", cliScript.toUtf8(), &up, &cliPath);
            auto makeManifest = [&repoA](const QString &upRepo) {
                return QStringLiteral(
                    "{\"schema_version\":1,\"pack_id\":\"p35ur\",\"build_config\":{\"pack_dir\":\"%1\","
                    "\"pack\":{\"pack_id\":\"p35ur\",\"skill_name\":\"sk35ur\",\"cli_name\":\"cli35ur\",\"upstream_repo\":\"%2\"}}}\n")
                    .arg(repoA, upRepo)
                    .toUtf8();
            };
            QVERIFY(write(packRoot + "/.skillpack-manifest.json", makeManifest("acme/one")));

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p35ur", "Pack 35 UR", "", up, loc, cliPath, repoA, "acme/one", "", packRoot));
            QVERIFY(b.selectPack("p35ur"));

            QVERIFY(write(packRoot + "/.skillpack-manifest.json", makeManifest("acme/hijacked")));
            b.runApplyUpdate(true);
            QVERIFY(!b.busy());
            QVERIFY2(b.lastError().contains("upstream_repo"), qPrintable(b.lastError()));
            QVERIFY(!QFileInfo::exists(marker));

            b.runApplyUpdate(false);
            QVERIFY(!b.busy());
            QVERIFY2(b.lastError().contains("upstream_repo"), qPrintable(b.lastError()));
            QVERIFY(!QFileInfo::exists(marker));
        }

        // 3. F149: Switching to sibling pack B while pack A rebuilds still refreshes B's visible updateState when A finishes.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r35_f149_reg.db";
            const QString sharedRepo = env.path() + "/r35_shared_repo";
            initGitRepo(sharedRepo);

            const QString canonShared = QFileInfo(sharedRepo).canonicalFilePath();
            QString upA, cliA, upB, cliB;
            const QByteArray scriptA = QStringLiteral(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"status\" ]; then\n"
                "  echo '{\"pack_id\":\"p35a\",\"upstream\":{\"upstream_repo\":\"\"},\"update\":{\"state\":\"update-available\",\"upstream_repo\":\"\",\"repo_dir\":\"%1\"}}'\n"
                "  exit 0\n"
                "fi\n"
                "exit 0\n").arg(canonShared).toUtf8();
            const QByteArray scriptB = QStringLiteral(
                "#!/bin/sh\n"
                "echo '{\"pack_id\":\"p35b\",\"upstream\":{\"upstream_repo\":\"\"},\"update\":{\"state\":\"update-available\",\"upstream_repo\":\"\",\"repo_dir\":\"%1\"}}'\n")
                .arg(canonShared).toUtf8();
            createPackRootWithCli(sharedRepo + "/rootA", "p35a", "Pack 35 A", "sk35a", "cli35a", scriptA, &upA, &cliA);
            createPackRootWithCli(sharedRepo + "/rootB", "p35b", "Pack 35 B", "sk35b", "cli35b", scriptB, &upB, &cliB);

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p35a", "Pack 35 A", "", upA, env.path() + "/locA/local.db", cliA, sharedRepo, "", "", sharedRepo + "/rootA"));
            QVERIFY(b.addPack("p35b", "Pack 35 B", "", upB, env.path() + "/locB/local.db", cliB, sharedRepo, "", "", sharedRepo + "/rootB"));

            QVERIFY(b.selectPack("p35b"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("update-available"));
            QVERIFY(b.m_cachedUpdateByPack.contains("p35b"));

            QVERIFY(b.selectPack("p35a"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("update-available"));

            auto resetHook = qScopeGuard([] { Backend::setAfterMaintenanceProcStartHookForTest(nullptr); });
            Backend::setAfterMaintenanceProcStartHookForTest([&]() {
                QVERIFY(b.selectPack("p35b"));
                QCOMPARE(b.packStatus().value("updateState").toString(), QString("update-available"));
            });
            b.runApplyUpdate(false);
            QVERIFY(b.busy());
            QCOMPARE(b.activePackId(), QString("p35b"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("update-available"));
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.activePackId(), QString("p35b"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));
            QVERIFY(!b.m_cachedUpdateByPack.contains("p35b"));
        }
    }

    void round36ConvergenceAndSecurity() {
        auto runGitCmd = [](const QString &repoDir, const QStringList &args) {
            QProcess gp;
            QProcessEnvironment ge = QProcessEnvironment::systemEnvironment();
            sanitizeGitTestEnv(ge);
            gp.setProcessEnvironment(ge);
            QStringList fullArgs = {QStringLiteral("-C"), repoDir};
            fullArgs << args;
            gp.start(QStringLiteral("git"), fullArgs);
            QVERIFY(gp.waitForFinished(5000));
            QCOMPARE(gp.exitCode(), 0);
        };
        auto initGitRepo = [&](const QString &repoDir) {
            QVERIFY(QDir().mkpath(repoDir));
            runGitCmd(repoDir, {"init"});
            runGitCmd(repoDir, {"config", "user.email", "test@example.invalid"});
            runGitCmd(repoDir, {"config", "user.name", "Test"});
            QVERIFY(write(repoDir + "/README.md", "seed\n"));
            runGitCmd(repoDir, {"add", "README.md"});
            runGitCmd(repoDir, {"commit", "-m", "init"});
        };

        auto readBytes = [](const QString &p) -> QByteArray {
            QFile f(p);
            if (!f.open(QIODevice::ReadOnly))
                return {};
            return f.readAll();
        };

        // 1. F117 & F152 & F153: GIT_CONFIG/GIT_OBJECT_DIRECTORY sentinels stay untouched, runApplyUpdate(true) passes --expected-repo-dir,
        // and pullFirst=true refuses when verified upstream_repo is empty.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r36_reg.db";
            const QString loc = env.path() + "/r36_loc/local.db";
            const QString repoA = env.path() + "/r36_repoA";
            const QString packRoot = env.path() + "/r36_root";
            const QString sentinelCfg = env.path() + "/sentinel.gitconfig";
            const QString argsLog = env.path() + "/r36_args.log";
            const QByteArray sentinelBody = "[core]\n\tbare = false\n# sentinel-unchanged\n";
            QVERIFY(write(sentinelCfg, sentinelBody));

            const QByteArray prevGitCfg = qgetenv("GIT_CONFIG");
            const QByteArray prevGitCfgGlobal = qgetenv("GIT_CONFIG_GLOBAL");
            const QByteArray prevGitObj = qgetenv("GIT_OBJECT_DIRECTORY");
            auto restoreGitEnv = qScopeGuard([&]() {
                if (prevGitCfg.isEmpty()) qunsetenv("GIT_CONFIG"); else qputenv("GIT_CONFIG", prevGitCfg);
                if (prevGitCfgGlobal.isEmpty()) qunsetenv("GIT_CONFIG_GLOBAL"); else qputenv("GIT_CONFIG_GLOBAL", prevGitCfgGlobal);
                if (prevGitObj.isEmpty()) qunsetenv("GIT_OBJECT_DIRECTORY"); else qputenv("GIT_OBJECT_DIRECTORY", prevGitObj);
            });
            qputenv("GIT_CONFIG", sentinelCfg.toUtf8());
            qputenv("GIT_CONFIG_GLOBAL", sentinelCfg.toUtf8());
            qputenv("GIT_OBJECT_DIRECTORY", (env.path() + "/bogus-objects").toUtf8());

            initGitRepo(repoA);
            QCOMPARE(readBytes(sentinelCfg), sentinelBody);

            const QString canonRepoA = QFileInfo(repoA).canonicalFilePath();
            QString up, cliPath;
            const QString cliScript = QStringLiteral("#!/bin/sh\nprintf '%s\\n' \"$@\" > '") + argsLog + QStringLiteral("'\nexit 0\n");
            createPackRootWithCli(packRoot, "p36", "Pack 36", "sk36", "cli36", cliScript.toUtf8(), &up, &cliPath);
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral(
                    "{\"schema_version\":1,\"pack_id\":\"p36\",\"build_config\":{\"pack_dir\":\"%1\","
                    "\"pack\":{\"pack_id\":\"p36\",\"skill_name\":\"sk36\",\"cli_name\":\"cli36\",\"upstream_repo\":\"acme/r36\"}}}\n")
                    .arg(repoA)
                    .toUtf8()));

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p36", "Pack 36", "", up, loc, cliPath, repoA, "acme/r36", "", packRoot));
            QVERIFY(b.selectPack("p36"));

            b.runApplyUpdate(true);
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.lastError(), QString());
            const QString logged = QString::fromUtf8(readBytes(argsLog));
            QVERIFY2(logged.contains("--expected-repo-dir\n" + canonRepoA), qPrintable(logged));
            QCOMPARE(readBytes(sentinelCfg), sentinelBody);

            // Empty verified upstream_repo: pullFirst=true refuses, pullFirst=false still runs.
            QVERIFY(QFile::remove(argsLog));
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral(
                    "{\"schema_version\":1,\"pack_id\":\"p36\",\"build_config\":{\"pack_dir\":\"%1\","
                    "\"pack\":{\"pack_id\":\"p36\",\"skill_name\":\"sk36\",\"cli_name\":\"cli36\",\"upstream_repo\":\"\"}}}\n")
                    .arg(repoA)
                    .toUtf8()));
            QVERIFY(b.addPack("p36", "Pack 36", "", up, loc, cliPath, repoA, "", "", packRoot));
            QVERIFY(b.selectPack("p36"));
            b.runApplyUpdate(true);
            QVERIFY(!b.busy());
            QVERIFY2(b.lastError().contains("upstream_repo"), qPrintable(b.lastError()));
            QVERIFY(!QFileInfo::exists(argsLog));

            b.runApplyUpdate(false);
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.lastError(), QString());
            QVERIFY(QFileInfo::exists(argsLog));
        }

        // 2. F147: addPack refuses instead of saving empty repo_dir when git discovery times out.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r36_f147_reg.db";
            const QString loc = env.path() + "/r36_f147_loc/local.db";
            const QString repoA = env.path() + "/r36_f147_repo";
            const QString packRoot = env.path() + "/r36_f147_root";
            initGitRepo(repoA);

            QString up, cliPath;
            createPackRootWithCli(packRoot, "p36to", "Pack 36 Timeout", "sk36to", "cli36to", "#!/bin/sh\nexit 0\n", &up, &cliPath);
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p36to\",\"build_config\":{\"pack_dir\":\"%1\"}}\n")
                    .arg(repoA)
                    .toUtf8()));

            Backend b(reg, nullptr, false);
            auto resetTimeout = qScopeGuard([] { Backend::setForceGitTopDirTimeoutForTest(false); });
            Backend::setForceGitTopDirTimeoutForTest(true);
            QVERIFY(!b.addPack("p36to", "Pack 36 Timeout", "", up, loc, cliPath, "", "", "", packRoot));
            QVERIFY2(b.lastError().contains("timed out"), qPrintable(b.lastError()));
            QVERIFY(b.packs().isEmpty());
        }
    }

    void round37FinalConvergence() {
        auto runGitCmd = [](const QString &repoDir, const QStringList &args) {
            QProcess gp;
            QProcessEnvironment ge = QProcessEnvironment::systemEnvironment();
            sanitizeGitTestEnv(ge);
            gp.setProcessEnvironment(ge);
            QStringList fullArgs = {QStringLiteral("-C"), repoDir};
            fullArgs << args;
            gp.start(QStringLiteral("git"), fullArgs);
            QVERIFY(gp.waitForFinished(5000));
            QCOMPARE(gp.exitCode(), 0);
        };
        auto initGitRepo = [&](const QString &repoDir) {
            QVERIFY(QDir().mkpath(repoDir));
            runGitCmd(repoDir, {"init"});
            runGitCmd(repoDir, {"config", "user.email", "test@example.invalid"});
            runGitCmd(repoDir, {"config", "user.name", "Test"});
            QVERIFY(write(repoDir + "/README.md", "seed\n"));
            runGitCmd(repoDir, {"add", "README.md"});
            runGitCmd(repoDir, {"commit", "-m", "init"});
        };

        // 1. F147: addPack refuses rendered packs whose manifest/pack_path is unreadable while accepting manual packs.
        {
            IsolatedEnvGuard env(true);
            const QString reg = env.path() + "/r37_f147_reg.db";
            const QString packRoot = env.path() + "/r37_f147_root";
            QString up, cliPath;
            createPackRootWithCli(packRoot, "p37mf", "Pack 37 MF", "sk37mf", "cli37mf", "#!/bin/sh\nexit 0\n", &up, &cliPath);
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p37mf\",\"build_config\":{\"pack_path\":\"%1/missing_pack.json\"}}\n")
                    .arg(env.path())
                    .toUtf8()));
            Backend b(reg, nullptr, false);
            QVERIFY(!b.addPack("p37mf", "Pack 37 MF", "", up, env.path() + "/r37_f147_loc/local.db", cliPath, "", "", "", packRoot));
            QVERIFY2(b.lastError().contains("build_config.pack_path") || b.lastError().contains("manifest"), qPrintable(b.lastError()));
            QVERIFY(b.packs().isEmpty());

            const QString manUp = env.path() + "/r37_manual_up.db";
            createSyntheticUpstreamDb(manUp, "p37man", "Pack 37 Manual", "s1", "Sym1");
            QVERIFY(b.addPack("p37man", "Pack 37 Manual", "", manUp, env.path() + "/r37_man_loc/local.db", "", "", "", "", ""));
            QVERIFY(b.upstreamHealthy());
        }

        // 2. F159: seedDefaultPackIfEmpty skips candidate when pack_dir git discovery times out instead of falling back to skill repo.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r37_f159_reg.db";
            const QString repoA = env.path() + "/r37_f159_repo_a";
            const QString repoB = env.path() + "/r37_f159_repo_b";
            initGitRepo(repoA);
            initGitRepo(repoB);

            const QString packRoot = repoB + "/rendered";
            QString up, cliPath;
            createPackRootWithCli(packRoot, "p37to", "Pack 37 F159", "sk37to", "cli37to", "#!/bin/sh\nexit 0\n", &up, &cliPath);
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p37to\",\"build_config\":{\"pack_dir\":\"%1\"}}\n")
                    .arg(repoA)
                    .toUtf8()));
            QVERIFY(QDir().mkpath(env.home() + "/.agents/skills"));
            const QString skillLink = env.home() + "/.agents/skills/sk37to";
            QVERIFY(QFile::link(packRoot + "/sk37to", skillLink));

            {
                auto resetTimeout = qScopeGuard([] { Backend::setForceGitTopDirTimeoutForTest(false); });
                Backend::setForceGitTopDirTimeoutForTest(true);
                Backend b(reg, nullptr, true);
                QVERIFY(b.packs().isEmpty());
            }
            Backend bOk(env.path() + "/r37_f159_reg_ok.db", nullptr, true);
            QCOMPARE(bOk.packs().size(), 1);
            QCOMPARE(QFileInfo(bOk.packStatus().value("repoDir").toString()).canonicalFilePath(), QFileInfo(repoA).canonicalFilePath());
        }

        // 3. F160: validateUpstreamSchemaAndContent parity for source URLs, orphan sources, audit_status, and citations.
        {
            IsolatedEnvGuard env(false);
            const QString baseUp = env.path() + "/r37_f160_base.db";
            createSyntheticUpstreamDb(baseUp, "p37u", "Pack 37 F160", "s1", "Sym1");
            {
                const QString cname = "seed_r37_f160";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(baseUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE problem_sources SET url = 'https://a.invalid/repo?next=https://example.com/docs&contact=alice@example.com' WHERE problem_id = 1"));
                    QVERIFY(q.exec("INSERT INTO problems VALUES (2, 's2', 'Unaudited', 'boot-kernel', 'Sym2', '', 'Fix2', '', 'low', 'rare', '', 'unaudited', '', '', '', '')"));
                    QVERIFY(q.exec("INSERT INTO problems_fts VALUES ('Sym2', 'Unaudited', '', 'Fix2', '', 2)"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend bOk(env.path() + "/r37_f160_ok_reg.db", nullptr, false);
            QVERIFY(bOk.addPack("p37u", "Pack 37 F160", "", baseUp, env.path() + "/r37_f160_ok_loc/local.db", "", "", ""));
            QVERIFY(bOk.upstreamHealthy());
            QVERIFY(bOk.packStatus().value("upstreamSchemaOk").toBool());

            const char *sqlCases[] = {
                "UPDATE problem_sources SET url = 'https://a.invalid/repo?next=https://user:1234%2Fpart&k=SECRET@mirror.invalid/repo'",
                "UPDATE problem_sources SET url = 'https://b.invalid&token=secret42/repo'",
                "UPDATE problem_sources SET url = 'https://user:pass@example.invalid/repo'",
                "INSERT INTO problem_sources VALUES (999, 'https://example.invalid/orphan')",
                "UPDATE problems SET audit_status = NULL WHERE id = 2",
                "UPDATE problems SET audit_status = 'bogus' WHERE id = 2",
                "DELETE FROM problem_sources WHERE problem_id = 1",
            };
            int ci = 0;
            for (const char *sql : sqlCases) {
                ++ci;
                const QString badUp = env.path() + QStringLiteral("/r37_f160_bad_%1.db").arg(ci);
                QVERIFY(QFile::copy(baseUp, badUp));
                {
                    const QString cname = QStringLiteral("mut_r37_f160_%1").arg(ci);
                    {
                        QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                        db.setDatabaseName(badUp);
                        QVERIFY(db.open());
                        QSqlQuery q(db);
                        QVERIFY(q.exec(QString::fromUtf8(sql)));
                        db.close();
                    }
                    QSqlDatabase::removeDatabase(cname);
                }
                Backend bBad(env.path() + QStringLiteral("/r37_f160_bad_reg_%1.db").arg(ci), nullptr, false);
                QVERIFY(bBad.addPack("p37u", "Pack 37 Bad", "", badUp, env.path() + QStringLiteral("/r37_f160_bad_loc_%1/local.db").arg(ci), "", "", ""));
                QVERIFY2(!bBad.upstreamHealthy(), sql);
                QVERIFY2(!bBad.packStatus().value("upstreamSchemaOk").toBool(), sql);
                QCOMPARE(bBad.packStatus().value("health").toString(), QStringLiteral("degraded"));
            }
        }
    }

    void round38FinalConvergence() {
        auto runGitCmd = [](const QString &repoDir, const QStringList &args) {
            QProcess gp;
            QProcessEnvironment ge = QProcessEnvironment::systemEnvironment();
            sanitizeGitTestEnv(ge);
            gp.setProcessEnvironment(ge);
            QStringList fullArgs = {QStringLiteral("-C"), repoDir};
            fullArgs << args;
            gp.start(QStringLiteral("git"), fullArgs);
            QVERIFY(gp.waitForFinished(5000));
            QCOMPARE(gp.exitCode(), 0);
        };
        auto initGitRepo = [&](const QString &repoDir) {
            QVERIFY(QDir().mkpath(repoDir));
            runGitCmd(repoDir, {"init"});
            runGitCmd(repoDir, {"config", "user.email", "test@example.invalid"});
            runGitCmd(repoDir, {"config", "user.name", "Test"});
            QVERIFY(write(repoDir + "/README.md", "seed\n"));
            runGitCmd(repoDir, {"add", "README.md"});
            runGitCmd(repoDir, {"commit", "-m", "init"});
        };

        // 1. F147: addPack refuses a supplied CLI when .skillpack-manifest.json is absent while accepting manual packs.
        {
            IsolatedEnvGuard env(true);
            const QString reg = env.path() + "/r38_f147_reg.db";
            const QString packRoot = env.path() + "/r38_f147_root";
            QString up, cliPath;
            createPackRootWithCli(packRoot, "p38mf", "Pack 38 NoMF", "sk38mf", "cli38mf", "#!/bin/sh\nexit 0\n", &up, &cliPath);
            QVERIFY(QFile::remove(packRoot + "/.skillpack-manifest.json"));

            Backend b(reg, nullptr, false);
            QVERIFY(!b.addPack("p38mf", "Pack 38 NoMF", "", up, env.path() + "/r38_f147_loc/local.db", cliPath, "", "", "", ""));
            QVERIFY2(b.lastError().contains("manifest"), qPrintable(b.lastError()));
            QVERIFY(b.packs().isEmpty());

            const QString manUp = env.path() + "/r38_manual_up.db";
            createSyntheticUpstreamDb(manUp, "p38man", "Pack 38 Manual", "s1", "Sym1");
            QVERIFY(b.addPack("p38man", "Pack 38 Manual", "", manUp, env.path() + "/r38_man_loc/local.db", "", "", "", "", ""));
            QVERIFY(b.upstreamHealthy());
        }

        // 2. F160 + Core R43: Rendered packs require all 3 schema groups; manual partial DBs remain allowed;
        //    trailing-dot & IDNA hosts pass; %3F/%23+%40 mixed delimiters and COLLATE NOCASE/RTRIM fail.
        {
            IsolatedEnvGuard env(true);
            const QString partUp = env.path() + "/r38_partial_up.db";
            createSyntheticUpstreamDb(partUp, "p38s", "Pack 38 Schema", "s1", "Sym1");
            {
                const QString cname = "strip_skills_r38";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(partUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DROP TABLE skill_sections_fts"));
                    QVERIFY(q.exec("DROP TABLE skill_sections"));
                    QVERIFY(q.exec("DROP TABLE skill_docs"));
                    QVERIFY(q.exec("DROP TABLE skills"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend bMan(env.path() + "/r38_part_man_reg.db", nullptr, false);
            QVERIFY(bMan.addPack("p38s", "Pack 38 Schema", "", partUp, env.path() + "/r38_part_man_loc/local.db", "", "", ""));
            QVERIFY(bMan.upstreamHealthy());
            QVERIFY(bMan.packStatus().value("upstreamSchemaOk").toBool());

            const QString rendRoot = env.path() + "/r38_rend_schema";
            QString rendUp, rendCli;
            createPackRootWithCli(rendRoot, "p38s", "Pack 38 Schema", "sk38s", "cli38s", "#!/bin/sh\nexit 0\n", &rendUp, &rendCli);
            QVERIFY(write(rendRoot + "/.skillpack-manifest.json", "{\"schema_version\":1,\"pack_id\":\"p38s\"}\n"));
            const QString rendBadUp = env.path() + "/r38_rend_bad_copy.db";
            QVERIFY(QFile::copy(rendUp, rendBadUp));
            {
                const QString cname = "drop_rend_skills_r38";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(rendUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DROP TABLE skill_sections_fts"));
                    QVERIFY(q.exec("DROP TABLE skill_sections"));
                    QVERIFY(q.exec("DROP TABLE skill_docs"));
                    QVERIFY(q.exec("DROP TABLE skills"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend bRendBad(env.path() + "/r38_rend_bad_reg.db", nullptr, false);
            QVERIFY(bRendBad.addPack("p38s", "Pack 38 Schema", "", rendUp, env.path() + "/r38_rend_bad_loc/local.db", rendCli, "", "", "", rendRoot));
            QVERIFY(!bRendBad.upstreamHealthy());
            QVERIFY(!bRendBad.packStatus().value("upstreamSchemaOk").toBool());
            QCOMPARE(bRendBad.packStatus().value("health").toString(), QStringLiteral("degraded"));

            // Valid trailing-dot & IDNA URLs pass.
            QVERIFY(QFile::remove(rendUp));
            QVERIFY(QFile::copy(rendBadUp, rendUp));
            {
                const QString cname = "seed_r38_hosts";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(rendUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("UPDATE problem_sources SET url = 'https://example.com./docs' WHERE problem_id = 1"));
                    QVERIFY(q.exec(QString::fromUtf8("INSERT INTO problem_sources VALUES (1, 'https://b\xc3\xbc" "cher.example/docs')")));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            Backend bHosts(env.path() + "/r38_hosts_reg.db", nullptr, false);
            QVERIFY(bHosts.addPack("p38s", "Pack 38 Schema", "", rendUp, env.path() + "/r38_hosts_loc/local.db", rendCli, "", "", "", rendRoot));
            QVERIFY2(bHosts.upstreamHealthy(), qPrintable(bHosts.lastError()));
            QVERIFY(bHosts.packStatus().value("upstreamSchemaOk").toBool());

            // Mixed %3F / %23 + %40, double-dot host, and COLLATE NOCASE/RTRIM fail.
            const char *badUrlSqls[] = {
                "UPDATE problem_sources SET url = 'https://a.invalid/repo?next=https://user:1234%3Fpart&k=SECRET%40mirror.invalid/repo'",
                "UPDATE problem_sources SET url = 'https://a.invalid/repo?next=https://user:1234%23part&k=SECRET%40mirror.invalid/repo'",
                "UPDATE problem_sources SET url = 'https://a.invalid/repo?next=https%3A%2F%2Fuser%3A1234%3Fpart&k=SECRET%40mirror.invalid/repo'",
                "UPDATE problem_sources SET url = 'https://example..com/docs'",
            };
            int bi = 0;
            for (const char *sql : badUrlSqls) {
                ++bi;
                const QString bu = env.path() + QStringLiteral("/r38_badu_%1.db").arg(bi);
                QVERIFY(QFile::copy(rendBadUp, bu));
                {
                    const QString cname = QStringLiteral("mut_r38_u_%1").arg(bi);
                    {
                        QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                        db.setDatabaseName(bu);
                        QVERIFY(db.open());
                        QSqlQuery q(db);
                        QVERIFY(q.exec(QString::fromUtf8(sql)));
                        db.close();
                    }
                    QSqlDatabase::removeDatabase(cname);
                }
                Backend bb(env.path() + QStringLiteral("/r38_badu_reg_%1.db").arg(bi), nullptr, false);
                QVERIFY(bb.addPack("p38s", "Pack 38 Schema", "", bu, env.path() + QStringLiteral("/r38_badu_loc_%1/local.db").arg(bi), "", "", ""));
                QVERIFY2(!bb.upstreamHealthy(), sql);
                QVERIFY2(!bb.packStatus().value("upstreamSchemaOk").toBool(), sql);
            }

            const QList<QPair<QString, QString>> colCases = {
                {"COLLATE NOCASE", "UNAUDITED"},
                {"COLLATE RTRIM", "unaudited "},
            };
            for (int ci = 0; ci < colCases.size(); ++ci) {
                const QString cu = env.path() + QStringLiteral("/r38_col_%1.db").arg(ci);
                QVERIFY(QFile::copy(rendBadUp, cu));
                {
                    const QString cname = QStringLiteral("mut_r38_col_%1").arg(ci);
                    {
                        QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                        db.setDatabaseName(cu);
                        QVERIFY(db.open());
                        QSqlQuery q(db);
                        QVERIFY(q.exec("DELETE FROM problem_sources"));
                        QVERIFY(q.exec(QStringLiteral(
                            "CREATE TABLE problems_alt ("
                            "id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT, "
                            "symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT, "
                            "severity TEXT, frequency TEXT, danger TEXT, audit_status TEXT %1, "
                            "audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT)").arg(colCases[ci].first)));
                        QVERIFY(q.exec("INSERT INTO problems_alt SELECT * FROM problems"));
                        QVERIFY(q.exec("DROP TABLE problems"));
                        QVERIFY(q.exec("ALTER TABLE problems_alt RENAME TO problems"));
                        q.prepare("UPDATE problems SET audit_status = ?");
                        q.addBindValue(colCases[ci].second);
                        QVERIFY(q.exec());
                        db.close();
                    }
                    QSqlDatabase::removeDatabase(cname);
                }
                Backend bc(env.path() + QStringLiteral("/r38_col_reg_%1.db").arg(ci), nullptr, false);
                QVERIFY(bc.addPack("p38s", "Pack 38 Schema", "", cu, env.path() + QStringLiteral("/r38_col_loc_%1/local.db").arg(ci), "", "", ""));
                QVERIFY(!bc.upstreamHealthy());
                QVERIFY(!bc.packStatus().value("upstreamSchemaOk").toBool());
            }
        }

        // 3. F163 + F117: Broken .git worktree marker and non-Git manifest pack_dir refuse checkout verification and never fall back.
        {
            IsolatedEnvGuard env(true);
            const QString brokenRepo = env.path() + "/r38_broken_wt";
            QVERIFY(QDir().mkpath(brokenRepo));
            QVERIFY(write(brokenRepo + "/.git", "gitdir: /nonexistent-r38-gitdir\n"));

            const QString wrapGit = env.path() + "/r38_wrap_git";
            initGitRepo(wrapGit);
            const QString packRoot = wrapGit + "/rendered-wt";
            const QString argsLog = env.path() + "/r38_cli_args.log";
            const QString cliScript = QStringLiteral("#!/bin/sh\nprintf '%s\\n' \"$@\" > '") + argsLog + QStringLiteral("'\nexit 0\n");
            QString up, cliPath;
            createPackRootWithCli(packRoot, "p38wt", "Pack 38 WT", "sk38wt", "cli38wt", cliScript.toUtf8(), &up, &cliPath);
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p38wt\",\"build_config\":{\"pack_dir\":\"%1\"}}\n")
                    .arg(brokenRepo)
                    .toUtf8()));

            Backend bAuto(env.path() + "/r38_wt_auto_reg.db", nullptr, false);
            QVERIFY(!bAuto.addPack("p38wt", "Pack 38 WT", "", up, env.path() + "/r38_wt_auto_loc/local.db", cliPath, "", "", "", packRoot));
            QVERIFY(bAuto.packs().isEmpty());

            Backend bMan(env.path() + "/r38_wt_man_reg.db", nullptr, false);
            QVERIFY(bMan.addPack("p38wt", "Pack 38 WT", "", up, env.path() + "/r38_wt_man_loc/local.db", cliPath, brokenRepo, "", "", packRoot));
            QVERIFY(bMan.selectPack("p38wt"));
            bMan.runApplyUpdate(false);
            QVERIFY(!bMan.busy());
            QVERIFY2(bMan.lastError().contains("repo_dir"), qPrintable(bMan.lastError()));
            QVERIFY(!QFileInfo::exists(argsLog));

            const QString nonGitSrc = env.path() + "/r38_nongit_src";
            QVERIFY(QDir().mkpath(nonGitSrc));
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p38wt\",\"build_config\":{\"pack_dir\":\"%1\"}}\n")
                    .arg(nonGitSrc)
                    .toUtf8()));
            Backend bF117(env.path() + "/r38_f117_reg.db", nullptr, false);
            QVERIFY(bF117.addPack("p38wt", "Pack 38 WT", "", up, env.path() + "/r38_f117_loc/local.db", cliPath, "", "", "", packRoot));
            QCOMPARE(bF117.packStatus().value("repoDir").toString(), QString());
            bF117.runApplyUpdate(false);
            QVERIFY(!bF117.busy());
            QVERIFY2(bF117.lastError().contains("repo_dir"), qPrintable(bF117.lastError()));
            QVERIFY(!QFileInfo::exists(argsLog));
            bF117.runApplyUpdate(true);
            QVERIFY(!bF117.busy());
            QVERIFY2(bF117.lastError().contains("repo_dir"), qPrintable(bF117.lastError()));
            QVERIFY(!QFileInfo::exists(argsLog));

            Backend bF117Wrap(env.path() + "/r38_f117w_reg.db", nullptr, false);
            QVERIFY(bF117Wrap.addPack("p38wt", "Pack 38 WT", "", up, env.path() + "/r38_f117w_loc/local.db", cliPath, wrapGit, "", "", packRoot));
            QVERIFY(bF117Wrap.selectPack("p38wt"));
            bF117Wrap.runApplyUpdate(false);
            QVERIFY(!bF117Wrap.busy());
            QVERIFY2(bF117Wrap.lastError().contains("repo_dir"), qPrintable(bF117Wrap.lastError()));
            QVERIFY(!QFileInfo::exists(argsLog));
        }
    }

    void round39FinalConvergence() {
        auto runGitCmd = [](const QString &repoDir, const QStringList &args) {
            QProcess gp;
            QProcessEnvironment ge = QProcessEnvironment::systemEnvironment();
            sanitizeGitTestEnv(ge);
            gp.setProcessEnvironment(ge);
            QStringList fullArgs = {QStringLiteral("-C"), repoDir};
            fullArgs << args;
            gp.start(QStringLiteral("git"), fullArgs);
            QVERIFY(gp.waitForFinished(5000));
            QCOMPARE(gp.exitCode(), 0);
        };
        auto initGitRepo = [&](const QString &repoDir) {
            QVERIFY(QDir().mkpath(repoDir));
            runGitCmd(repoDir, {"init"});
            runGitCmd(repoDir, {"config", "user.email", "test@example.invalid"});
            runGitCmd(repoDir, {"config", "user.name", "Test"});
            QVERIFY(write(repoDir + "/README.md", "seed\n"));
            runGitCmd(repoDir, {"add", "README.md"});
            runGitCmd(repoDir, {"commit", "-m", "init"});
        };

        // 1. F160 / F97: Discovery skips incomplete rendered DB and does not let it shadow a valid DB with same pack_id.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r39_disc_reg.db";
            const QString badRoot = env.path() + "/packs/r39-bad";
            const QString okRoot = env.path() + "/packs/r39-ok";
            QString badUp, badCli, okUp, okCli;
            createPackRootWithCli(badRoot, "dup-r39", "Dup Bad", "a-bad-sk", "dupcli", "#!/bin/sh\nexit 0\n", &badUp, &badCli);
            createPackRootWithCli(okRoot, "dup-r39", "Dup Ok", "b-ok-sk", "dupcli", "#!/bin/sh\nexit 0\n", &okUp, &okCli);
            {
                const QString cname = "r39_drop_skills";
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(badUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    QVERIFY(q.exec("DROP TABLE skill_sections_fts"));
                    QVERIFY(q.exec("DROP TABLE skill_sections"));
                    QVERIFY(q.exec("DROP TABLE skill_docs"));
                    QVERIFY(q.exec("DROP TABLE skills"));
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
            }
            QVERIFY(QDir().mkpath(env.home() + "/.agents/skills"));
            QVERIFY(QFile::link(badRoot + "/a-bad-sk", env.home() + "/.agents/skills/a-bad-sk"));
            QVERIFY(QFile::link(okRoot + "/b-ok-sk", env.home() + "/.agents/skills/b-ok-sk"));

            Backend bDisc(reg, nullptr, true);
            QCOMPARE(bDisc.packs().size(), 1);
            QCOMPARE(bDisc.activePackId(), QString("dup-r39"));
            QCOMPARE(QFileInfo(bDisc.activeUpstreamDb()).canonicalFilePath(), QFileInfo(okUp).canonicalFilePath());
            QVERIFY(bDisc.upstreamHealthy());
        }

        // 2. F161: Removing manifest clears cached checkout-derived status (updateState and localRepoHead).
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r39_f161_reg.db";
            const QString repoA = env.path() + "/r39_f161_repo";
            initGitRepo(repoA);
            const QString canonRepoA = QFileInfo(repoA).canonicalFilePath();
            const QString packRoot = env.path() + "/r39_f161_root";
            QString up, cliPath;
            const QByteArray cliScript = QStringLiteral(
                "#!/bin/sh\n"
                "echo '{\"pack_id\":\"p39f161\",\"upstream\":{\"upstream_repo\":\"acme/r39\"},\"update\":{\"state\":\"rebuild-needed\",\"upstream_repo\":\"acme/r39\",\"repo_dir\":\"%1\",\"local_repo_head\":\"0123456789abcdef0123456789abcdef01234567\"}}'\n")
                .arg(canonRepoA)
                .toUtf8();
            createPackRootWithCli(packRoot, "p39f161", "Pack 39 F161", "sk39", "cli39", cliScript, &up, &cliPath);
            QVERIFY(write(
                packRoot + "/.skillpack-manifest.json",
                QStringLiteral(
                    "{\"schema_version\":1,\"pack_id\":\"p39f161\",\"build_config\":{\"pack_dir\":\"%1\","
                    "\"pack\":{\"pack_id\":\"p39f161\",\"skill_name\":\"sk39\",\"cli_name\":\"cli39\",\"upstream_repo\":\"acme/r39\"}}}\n")
                    .arg(repoA)
                    .toUtf8()));

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p39f161", "Pack 39 F161", "", up, env.path() + "/r39_f161_loc/local.db", cliPath, repoA, "acme/r39", "", packRoot));
            QVERIFY(b.selectPack("p39f161"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("rebuild-needed"));
            QCOMPARE(b.packStatus().value("localRepoHead").toString(), QString("0123456789abcdef0123456789abcdef01234567"));

            QVERIFY(QFile::remove(packRoot + "/.skillpack-manifest.json"));
            b.refreshAll();
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));
            QCOMPARE(b.packStatus().value("localRepoHead").toString(), QString());
        }

        // 3. F140 + F114 + F131: Cross-language host & mixed-encoding URL checks match Core R44.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r39_url_reg.db";
            const QString seedUp = env.path() + "/r39_url_seed.db";
            createSyntheticUpstreamDb(seedUp, "p39u", "Pack 39 URL", "s39", "Sym 39");
            const QString testUp = env.path() + "/r39_url_test.db";

            const QStringList goodUrls = {
                QString::fromUtf8("https://b\xc3\xbc" "cher.example/docs"),
                QStringLiteral("https://example.com./docs"),
                QString::fromUtf8("https://\xd9\x85\xd8\xab\xd8\xa7\xd9\x84.example/docs"),
                QStringLiteral("https://a.invalid/repo?url=https%3A%2F%2Fa.invalid%3A443%2Fdocs&email=dev%40example.invalid"),
            };
            for (int i = 0; i < goodUrls.size(); ++i) {
                QFile::remove(testUp);
                QVERIFY(QFile::copy(seedUp, testUp));
                const QString cname = QStringLiteral("r39_good_url_%1").arg(i);
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(testUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                    q.addBindValue(goodUrls.at(i));
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
                Backend b(env.path() + QStringLiteral("/r39_g_%1.db").arg(i), nullptr, false);
                QVERIFY(b.addPack("p39u", "Pack 39 URL", "", testUp, env.path() + QStringLiteral("/r39_gl_%1/local.db").arg(i), "", "", ""));
                QVERIFY2(b.upstreamHealthy(), qPrintable(goodUrls.at(i) + " -> " + b.lastError()));
            }

            const QStringList badUrls = {
                QString::fromUtf8("https://\xd9\x85\xd8\xab\xd8\xa7\xd9\x84" "1.example/docs"),
                QStringLiteral("https://foo.-bar.example/docs"),
                QStringLiteral("https://foo.bar-.example/docs"),
                QStringLiteral("https://a.invalid/repo?next=https:%2F%2Fuser:1234%3Fpart&k=SECRET%40mirror.invalid/repo"),
            };
            for (int i = 0; i < badUrls.size(); ++i) {
                QFile::remove(testUp);
                QVERIFY(QFile::copy(seedUp, testUp));
                const QString cname = QStringLiteral("r39_bad_url_%1").arg(i);
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(testUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                    q.addBindValue(badUrls.at(i));
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
                Backend b(env.path() + QStringLiteral("/r39_b_%1.db").arg(i), nullptr, false);
                QVERIFY(b.addPack("p39u", "Pack 39 URL", "", testUp, env.path() + QStringLiteral("/r39_bl_%1/local.db").arg(i), "", "", ""));
                QVERIFY2(!b.upstreamHealthy(), qPrintable(badUrls.at(i)));
            }
        }
    }

    void round40FinalConvergence() {
        auto runGitCmd = [](const QString &repoDir, const QStringList &args) {
            QProcess gp;
            QProcessEnvironment ge = QProcessEnvironment::systemEnvironment();
            sanitizeGitTestEnv(ge);
            gp.setProcessEnvironment(ge);
            QStringList fullArgs = {QStringLiteral("-C"), repoDir};
            fullArgs << args;
            gp.start(QStringLiteral("git"), fullArgs);
            QVERIFY(gp.waitForFinished(5000));
            QCOMPARE(gp.exitCode(), 0);
        };
        auto initGitRepo = [&](const QString &repoDir) {
            QVERIFY(QDir().mkpath(repoDir));
            runGitCmd(repoDir, {"init"});
            runGitCmd(repoDir, {"config", "user.email", "test@example.invalid"});
            runGitCmd(repoDir, {"config", "user.name", "Test"});
            QVERIFY(write(repoDir + "/README.md", "seed\n"));
            runGitCmd(repoDir, {"add", "README.md"});
            runGitCmd(repoDir, {"commit", "-m", "init"});
        };

        // 1. F147 / F117 / F163: Broken .git at packRoot (when build_config.pack_dir is absent) is rejected on addPack and runApplyUpdate.
        {
            IsolatedEnvGuard env(true);
            const QString packRoot = env.path() + "/r40_broken_root";
            const QString argsLog = env.path() + "/r40_args.log";
            const QString cliScript = QStringLiteral("#!/bin/sh\necho RAN > '") + argsLog + QStringLiteral("'\nexit 0\n");
            QString up, cliPath;
            createPackRootWithCli(packRoot, "p40root", "Pack 40 Root", "sk40", "cli40", cliScript.toUtf8(), &up, &cliPath);
            QVERIFY(write(packRoot + "/.git", "gitdir: /nonexistent-r40-gitdir\n"));

            Backend bReject(env.path() + "/r40_brk_reg.db", nullptr, false);
            QVERIFY(!bReject.addPack("p40root", "Pack 40 Root", "", up, env.path() + "/r40_brk_loc/local.db", cliPath, "", "", "", packRoot));
            QVERIFY(bReject.packs().isEmpty());

            // Pre-seed healthy pack then corrupt packRoot/.git behind it: both rebuild modes refuse before launch.
            QVERIFY(QFile::remove(packRoot + "/.git"));
            const QString preReg = env.path() + "/r40_pre_reg.db";
            Backend bPre(preReg, nullptr, false);
            QVERIFY(bPre.addPack("p40root", "Pack 40 Root", "", up, env.path() + "/r40_pre_loc/local.db", cliPath, "", "", "", packRoot));
            QVERIFY(bPre.selectPack("p40root"));
            QVERIFY(write(packRoot + "/.git", "gitdir: /nonexistent-r40-gitdir\n"));
            bPre.runApplyUpdate(false);
            QVERIFY(!bPre.busy());
            QVERIFY2(bPre.lastError().contains("repo_dir"), qPrintable(bPre.lastError()));
            QVERIFY(!QFileInfo::exists(argsLog));
            bPre.runApplyUpdate(true);
            QVERIFY(!bPre.busy());
            QVERIFY(!QFileInfo::exists(argsLog));

            // Manual DB-only registration remains accepted.
            const QString manUp = env.path() + "/r40_man_up.db";
            createSyntheticUpstreamDb(manUp, "p40man", "Pack 40 Man", "s40", "Sym40");
            Backend bMan(env.path() + "/r40_man_reg.db", nullptr, false);
            QVERIFY(bMan.addPack("p40man", "Pack 40 Man", "", manUp, env.path() + "/r40_man_loc/local.db", "", "", "", "", ""));
            QVERIFY(bMan.upstreamHealthy());
        }

        // 2. F161: Changing manifest build_config.pack_dir from checkout A to B invalidates cached checkout status in Qt.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r40_f161_reg.db";
            const QString repoA = env.path() + "/r40_repoA";
            const QString repoB = env.path() + "/r40_repoB";
            initGitRepo(repoA);
            initGitRepo(repoB);
            const QString canonRepoA = QFileInfo(repoA).canonicalFilePath();
            const QString packRoot = env.path() + "/r40_f161_root";
            QString up, cliPath;
            const QByteArray cliScript = QStringLiteral(
                "#!/bin/sh\n"
                "echo '{\"pack_id\":\"p40f161\",\"upstream\":{\"upstream_repo\":\"acme/r40\"},\"update\":{\"state\":\"rebuild-needed\",\"upstream_repo\":\"acme/r40\",\"repo_dir\":\"%1\",\"local_repo_head\":\"1111111111111111111111111111111111111111\"}}'\n")
                .arg(canonRepoA)
                .toUtf8();
            createPackRootWithCli(packRoot, "p40f161", "Pack 40 F161", "sk40f", "cli40f", cliScript, &up, &cliPath);
            auto writeMf = [&](const QString &repoDir) {
                return write(
                    packRoot + "/.skillpack-manifest.json",
                    QStringLiteral(
                        "{\"schema_version\":1,\"pack_id\":\"p40f161\",\"build_config\":{\"pack_dir\":\"%1\","
                        "\"pack\":{\"pack_id\":\"p40f161\",\"skill_name\":\"sk40f\",\"cli_name\":\"cli40f\",\"upstream_repo\":\"acme/r40\"}}}\n")
                        .arg(repoDir)
                        .toUtf8());
            };
            QVERIFY(writeMf(repoA));

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p40f161", "Pack 40 F161", "", up, env.path() + "/r40_f161_loc/local.db", cliPath, repoA, "acme/r40", "", packRoot));
            QVERIFY(b.selectPack("p40f161"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("rebuild-needed"));
            QCOMPARE(b.packStatus().value("localRepoHead").toString(), QString("1111111111111111111111111111111111111111"));

            QVERIFY(writeMf(repoB));
            b.refreshAll();
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));
            QCOMPARE(b.packStatus().value("localRepoHead").toString(), QString());
        }

        // 3. F140 + F114 + F131 parity: hyphen boundaries, U+08A0, IPv6, and %2F parameter split.
        {
            IsolatedEnvGuard env(false);
            const QString seedUp = env.path() + "/r40_url_seed.db";
            createSyntheticUpstreamDb(seedUp, "p40u", "Pack 40 URL", "s40u", "Sym 40");
            const QString testUp = env.path() + "/r40_url_test.db";

            const QStringList goodUrls = {
                QString::fromUtf8("https://b\xc3\xbc" "cher.example/docs"),
                QString::fromUtf8("https://\xd9\x85\xd8\xab\xd8\xa7\xd9\x84.example/docs"),
                QStringLiteral("https://a.invalid/repo?url=https%3A%2F%2F%5B%3A%3A1%5D%3A443%2Fdocs&email=dev%40example.invalid"),
            };
            for (int i = 0; i < goodUrls.size(); ++i) {
                QFile::remove(testUp);
                QVERIFY(QFile::copy(seedUp, testUp));
                const QString cname = QStringLiteral("r40_good_url_%1").arg(i);
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(testUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                    q.addBindValue(goodUrls.at(i));
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
                Backend b(env.path() + QStringLiteral("/r40_g_%1.db").arg(i), nullptr, false);
                QVERIFY(b.addPack("p40u", "Pack 40 URL", "", testUp, env.path() + QStringLiteral("/r40_gl_%1/local.db").arg(i), "", "", ""));
                QVERIFY2(b.upstreamHealthy(), qPrintable(goodUrls.at(i) + " -> " + b.lastError()));
            }

            const QStringList badUrls = {
                QString::fromUtf8("https://-\xc3\xa9.example/docs"),
                QString::fromUtf8("https://\xc3\xa9-.example/docs"),
                QString::fromUtf8("https://a\xe0\xa2\xa0.example/docs"),
                QStringLiteral("https://a.invalid/repo?next=https%3A%2F%2Fuser%3A1234%2Fpart&k=SECRET%40mirror.invalid/repo"),
            };
            for (int i = 0; i < badUrls.size(); ++i) {
                QFile::remove(testUp);
                QVERIFY(QFile::copy(seedUp, testUp));
                const QString cname = QStringLiteral("r40_bad_url_%1").arg(i);
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(testUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                    q.addBindValue(badUrls.at(i));
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
                Backend b(env.path() + QStringLiteral("/r40_b_%1.db").arg(i), nullptr, false);
                QVERIFY(b.addPack("p40u", "Pack 40 URL", "", testUp, env.path() + QStringLiteral("/r40_bl_%1/local.db").arg(i), "", "", ""));
                QVERIFY2(!b.upstreamHealthy(), qPrintable(badUrls.at(i)));
            }
        }
    }

    void round41FinalConvergence() {
        auto runGitCmd = [](const QString &repoDir, const QStringList &args) {
            QProcess gp;
            QProcessEnvironment ge = QProcessEnvironment::systemEnvironment();
            sanitizeGitTestEnv(ge);
            gp.setProcessEnvironment(ge);
            QStringList fullArgs = {QStringLiteral("-C"), repoDir};
            fullArgs << args;
            gp.start(QStringLiteral("git"), fullArgs);
            QVERIFY(gp.waitForFinished(5000));
            QCOMPARE(gp.exitCode(), 0);
        };
        auto initGitRepo = [&](const QString &repoDir, const QString &markerFile = QStringLiteral("README.md")) {
            QVERIFY(QDir().mkpath(repoDir));
            runGitCmd(repoDir, {"init"});
            runGitCmd(repoDir, {"config", "user.email", "test@example.invalid"});
            runGitCmd(repoDir, {"config", "user.name", "Test"});
            QVERIFY(write(repoDir + "/" + markerFile, "seed\n"));
            runGitCmd(repoDir, {"add", markerFile});
            runGitCmd(repoDir, {"commit", "-m", "init"});
        };

        // 1. F147 / F117 / F163: Dangling .git symlink at packRoot (with empty registered repo_dir) blocks runApplyUpdate(false) & degrades.
        {
            IsolatedEnvGuard env(true);
            const QString packRoot = env.path() + "/r41_dang_root";
            const QString argsLog = env.path() + "/r41_args.log";
            const QString cliScript = QStringLiteral("#!/bin/sh\necho RAN > '") + argsLog + QStringLiteral("'\nexit 0\n");
            QString up, cliPath;
            createPackRootWithCli(packRoot, "p41dang", "Pack 41 Dang", "sk41d", "cli41d", cliScript.toUtf8(), &up, &cliPath);
            const QString reg = env.path() + "/r41_dang_reg.db";
            {
                Backend bSeed(reg, nullptr, false);
                QVERIFY(bSeed.addPack("p41dang", "Pack 41 Dang", "", up, env.path() + "/r41_dang_loc/local.db", cliPath, "", "", "", packRoot));
            }
            QVERIFY(QFile::link(env.path() + "/nonexistent-git-target", packRoot + "/.git"));
            Backend b(reg, nullptr, false);
            QVERIFY(b.selectPack("p41dang"));
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
            b.runApplyUpdate(false);
            QVERIFY(!b.busy());
            QVERIFY2(b.lastError().contains("repo_dir"), qPrintable(b.lastError()));
            QVERIFY(!QFileInfo::exists(argsLog));
        }

        // 2. F160 / F97 / F117: Discovery rejects missing-install.sh+missing-pack_dir and broken-root+nested-git candidates without reserving pack_id.
        {
            IsolatedEnvGuard env(false);
            const QString skillsDir = env.home() + "/.agents/skills";
            QVERIFY(QDir().mkpath(skillsDir));

            // 2a: Missing install.sh + missing declared pack_dir.
            const QString rootNoInst = env.path() + "/packs/a1_noinst";
            QString upNoInst, cliNoInst;
            createPackRootWithCli(rootNoInst, "dup41qt", "Bad NoInst", "sk41n", "cli41n", "#!/bin/sh\nexit 0\n", &upNoInst, &cliNoInst);
            QVERIFY(QFile::remove(rootNoInst + "/install.sh"));
            QVERIFY(write(
                rootNoInst + "/.skillpack-manifest.json",
                QStringLiteral("{\"schema_version\":1,\"pack_id\":\"dup41qt\",\"build_config\":{\"pack_dir\":\"%1/missing-src\"}}\n")
                    .arg(env.path())
                    .toUtf8()));
            QVERIFY(QFile::link(rootNoInst + "/sk41n", skillsDir + "/a1-noinst"));

            // 2b: Broken pack_root .git + valid nested git repo inside skill dir.
            const QString rootNest = env.path() + "/packs/a2_nest";
            QString upNest, cliNest;
            createPackRootWithCli(rootNest, "dup41qt", "Bad Nest", "sk41s", "cli41s", "#!/bin/sh\nexit 0\n", &upNest, &cliNest);
            initGitRepo(rootNest + "/sk41s", QStringLiteral("MARKER.md"));
            QVERIFY(write(rootNest + "/.git", "gitdir: /nonexistent-r41-root\n"));
            QVERIFY(QFile::link(rootNest + "/sk41s", skillsDir + "/a2-nest"));

            // 2c: Subsequent valid candidate with same pack_id.
            const QString rootOk = env.path() + "/packs/b_ok";
            QString upOk, cliOk;
            createPackRootWithCli(rootOk, "dup41qt", "Good 41 Qt", "sk41ok", "cli41ok", "#!/bin/sh\nexit 0\n", &upOk, &cliOk);
            QVERIFY(QFile::link(rootOk + "/sk41ok", skillsDir + "/b-ok"));

            Backend b(env.path() + "/r41_disc_reg.db", nullptr, true);
            QCOMPARE(b.packs().size(), 1);
            QCOMPARE(b.activePackId(), QString("dup41qt"));
            QCOMPARE(b.activePackName(), QString("Good 41 Qt"));
            QCOMPARE(QFileInfo(b.activeUpstreamDb()).canonicalFilePath(), QFileInfo(upOk).canonicalFilePath());
        }

        // 3. F161: Empty registered repo_dir still verifies resolved checkout on status check and invalidates when checkout changes A -> B.
        {
            IsolatedEnvGuard env(false);
            const QString repoA = env.path() + "/r41_repoA";
            const QString repoB = env.path() + "/r41_repoB";
            initGitRepo(repoA);
            initGitRepo(repoB);
            const QString canonRepoA = QFileInfo(repoA).canonicalFilePath();
            const QString canonRepoB = QFileInfo(repoB).canonicalFilePath();
            const QString packRoot = env.path() + "/r41_f161_root";
            const QString fakeRepoFlag = env.path() + "/r41_lie.flag";
            const QByteArray cliScript = QStringLiteral(
                "#!/bin/sh\n"
                "if [ -f '%3' ]; then\n"
                "  echo '{\"pack_id\":\"p41f161\",\"upstream\":{\"upstream_repo\":\"acme/r41\"},\"update\":{\"state\":\"rebuild-needed\",\"upstream_repo\":\"acme/r41\",\"repo_dir\":\"%2\",\"local_repo_head\":\"2222222222222222222222222222222222222222\"}}'\n"
                "else\n"
                "  echo '{\"pack_id\":\"p41f161\",\"upstream\":{\"upstream_repo\":\"acme/r41\"},\"update\":{\"state\":\"rebuild-needed\",\"upstream_repo\":\"acme/r41\",\"repo_dir\":\"%1\",\"local_repo_head\":\"1111111111111111111111111111111111111111\"}}'\n"
                "fi\n")
                .arg(canonRepoA, canonRepoB, fakeRepoFlag)
                .toUtf8();
            QString up, cliPath;
            createPackRootWithCli(packRoot, "p41f161", "Pack 41 F161", "sk41f", "cli41f", cliScript, &up, &cliPath);
            QVERIFY(QDir().mkpath(env.home() + "/.local/bin"));
            QVERIFY(QFile::link(cliPath, env.home() + "/.local/bin/cli41f"));
            auto writeMf = [&](const QString &repoDir) {
                return write(
                    packRoot + "/.skillpack-manifest.json",
                    QStringLiteral(
                        "{\"schema_version\":1,\"pack_id\":\"p41f161\",\"build_config\":{\"pack_dir\":\"%1\","
                        "\"pack\":{\"pack_id\":\"p41f161\",\"skill_name\":\"sk41f\",\"cli_name\":\"cli41f\",\"upstream_repo\":\"acme/r41\"}}}\n")
                        .arg(repoDir)
                        .toUtf8());
            };
            const QString plainSrc = env.path() + "/r41_plain_src";
            QVERIFY(QDir().mkpath(plainSrc));
            QVERIFY(writeMf(plainSrc));

            Backend b(env.path() + "/r41_f161_reg.db", nullptr, false);
            QVERIFY(b.addPack("p41f161", "Pack 41 F161", "", up, env.path() + "/r41_f161_loc/local.db", cliPath, "", "acme/r41", "", packRoot));
            QVERIFY(b.selectPack("p41f161"));
            QCOMPARE(b.packStatus().value("repoDir").toString(), QString());

            // Now point manifest to repoA while registered repo_dir remains empty.
            QVERIFY(writeMf(repoA));
            b.refreshAll();

            // CLI lying with repoB while manifest resolves to repoA is rejected even with empty registered repo_dir.
            QVERIFY(write(fakeRepoFlag, "1"));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QVERIFY2(b.lastError().contains("repo_dir"), qPrintable(b.lastError()));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));

            // Honest CLI with repoA populates cache.
            QVERIFY(QFile::remove(fakeRepoFlag));
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("rebuild-needed"));
            QCOMPARE(b.packStatus().value("localRepoHead").toString(), QString("1111111111111111111111111111111111111111"));

            // Changing manifest build_config.pack_dir from repoA to repoB invalidates cached status even when registered repo_dir is empty.
            QVERIFY(writeMf(repoB));
            b.refreshAll();
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));
            QCOMPARE(b.packStatus().value("localRepoHead").toString(), QString());

            // Switching manifest back to repoA then to an existing plain non-git dir stays healthy while keeping invalidated cache empty,
            // and switching to a missing pack_dir degrades status.
            QVERIFY(writeMf(repoA));
            b.refreshAll();
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("rebuild-needed"));

            QVERIFY(writeMf(plainSrc));
            b.refreshAll();
            QCOMPARE(b.packStatus().value("health").toString(), QString("healthy"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));
            QCOMPARE(b.packStatus().value("localRepoHead").toString(), QString());

            QVERIFY(writeMf(env.path() + "/r41_missing_src"));
            b.refreshAll();
            QCOMPARE(b.packStatus().value("health").toString(), QString("degraded"));
        }

        // 4. F140 + F114 + F131 parity: fullwidth hyphens, '--' at [2:4], 6th-round %2540, and localhost:443/docs.
        {
            IsolatedEnvGuard env(false);
            const QString seedUp = env.path() + "/r41_url_seed.db";
            createSyntheticUpstreamDb(seedUp, "p41u", "Pack 41 URL", "s41u", "Sym 41");
            const QString testUp = env.path() + "/r41_url_test.db";

            const QStringList goodUrls = {
                QStringLiteral("https://ab--cd.example/docs"),
                QString::fromUtf8("https://\xc3\xa9--\xc3\xa9.example/docs"),
                QStringLiteral("https://a.invalid/repo?url=https%3A%2F%2Flocalhost%3A443%2Fdocs&email=dev%40example.invalid"),
                QStringLiteral("https://a.invalid/repo#url=https%3A%2F%2Flocalhost%3A443%2Fdocs&email=dev%40example.invalid"),
            };
            for (int i = 0; i < goodUrls.size(); ++i) {
                QFile::remove(testUp);
                QVERIFY(QFile::copy(seedUp, testUp));
                const QString cname = QStringLiteral("r41_good_url_%1").arg(i);
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(testUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                    q.addBindValue(goodUrls.at(i));
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
                Backend b(env.path() + QStringLiteral("/r41_g_%1.db").arg(i), nullptr, false);
                QVERIFY(b.addPack("p41u", "Pack 41 URL", "", testUp, env.path() + QStringLiteral("/r41_gl_%1/local.db").arg(i), "", "", ""));
                QVERIFY2(b.upstreamHealthy(), qPrintable(goodUrls.at(i) + " -> " + b.lastError()));
            }

            const QStringList badUrls = {
                QString::fromUtf8("https://ab--\xc3\xa9.example/docs"),
                QString::fromUtf8("https://\xef\xbc\x8d\xc3\xa9.example/docs"),
                QString::fromUtf8("https://\xc3\xa9\xef\xbc\x8d.example/docs"),
                QString::fromUtf8("https://ab\xef\xbc\x8d\xef\xbc\x8d""cd.example/docs"),
                QStringLiteral("https://a.invalid/repo?next=https%3A%2F%2Fuser%3A1234%2Fpart&k=SECRET%252525252540mirror.invalid/repo"),
                QStringLiteral("https://a.invalid/repo#next=https%3A%2F%2Fuser%3A1234%2Fpart&k=SECRET%252525252540mirror.invalid/repo"),
            };
            for (int i = 0; i < badUrls.size(); ++i) {
                QFile::remove(testUp);
                QVERIFY(QFile::copy(seedUp, testUp));
                const QString cname = QStringLiteral("r41_bad_url_%1").arg(i);
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(testUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                    q.addBindValue(badUrls.at(i));
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
                Backend b(env.path() + QStringLiteral("/r41_b_%1.db").arg(i), nullptr, false);
                QVERIFY(b.addPack("p41u", "Pack 41 URL", "", testUp, env.path() + QStringLiteral("/r41_bl_%1/local.db").arg(i), "", "", ""));
                QVERIFY2(!b.upstreamHealthy(), qPrintable(badUrls.at(i)));
            }
        }
    }

    void round42FinalConvergence() {
        auto runGitCmd = [](const QString &repoDir, const QStringList &args) {
            QProcess gp;
            QProcessEnvironment ge = QProcessEnvironment::systemEnvironment();
            sanitizeGitTestEnv(ge);
            gp.setProcessEnvironment(ge);
            QStringList fullArgs = {QStringLiteral("-C"), repoDir};
            fullArgs << args;
            gp.start(QStringLiteral("git"), fullArgs);
            QVERIFY(gp.waitForFinished(5000));
            QCOMPARE(gp.exitCode(), 0);
        };
        auto initGitRepo = [&](const QString &repoDir) {
            QVERIFY(QDir().mkpath(repoDir));
            runGitCmd(repoDir, {"init"});
            runGitCmd(repoDir, {"config", "user.email", "test@example.invalid"});
            runGitCmd(repoDir, {"config", "user.name", "Test"});
            QVERIFY(write(repoDir + "/README.md", "seed\n"));
            runGitCmd(repoDir, {"add", "README.md"});
            runGitCmd(repoDir, {"commit", "-m", "init"});
        };

        // 1. F161 / F149: Shared checkout rebuild invalidates sibling pack B even when B has empty registered repo_dir.
        {
            IsolatedEnvGuard env(false);
            const QString reg = env.path() + "/r42_f149_reg.db";
            const QString sharedRepo = env.path() + "/r42_shared_repo";
            const QString plainSrc = env.path() + "/r42_plain_src";
            initGitRepo(sharedRepo);
            QVERIFY(QDir().mkpath(plainSrc));
            const QString canonShared = QFileInfo(sharedRepo).canonicalFilePath();

            QString upA, cliA, upB, cliB;
            const QByteArray scriptA = QStringLiteral(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"status\" ]; then\n"
                "  echo '{\"pack_id\":\"p42a\",\"upstream\":{\"upstream_repo\":\"\"},\"update\":{\"state\":\"update-available\",\"upstream_repo\":\"\",\"repo_dir\":\"%1\"}}'\n"
                "  exit 0\n"
                "fi\n"
                "exit 0\n").arg(canonShared).toUtf8();
            const QByteArray scriptB = QStringLiteral(
                "#!/bin/sh\n"
                "echo '{\"pack_id\":\"p42b\",\"upstream\":{\"upstream_repo\":\"\"},\"update\":{\"state\":\"update-available\",\"upstream_repo\":\"\",\"repo_dir\":\"%1\"}}'\n")
                .arg(canonShared).toUtf8();
            createPackRootWithCli(sharedRepo + "/rootA", "p42a", "Pack 42 A", "sk42a", "cli42a", scriptA, &upA, &cliA);
            createPackRootWithCli(env.path() + "/rootB", "p42b", "Pack 42 B", "sk42b", "cli42b", scriptB, &upB, &cliB);
            const QString rootB = env.path() + "/rootB";
            auto writeMfB = [&](const QString &srcDir) {
                return write(
                    rootB + "/.skillpack-manifest.json",
                    QStringLiteral("{\"schema_version\":1,\"pack_id\":\"p42b\",\"build_config\":{\"pack_dir\":\"%1\"}}\n")
                        .arg(srcDir)
                        .toUtf8());
            };
            QVERIFY(writeMfB(plainSrc));

            Backend b(reg, nullptr, false);
            QVERIFY(b.addPack("p42a", "Pack 42 A", "", upA, env.path() + "/loc42a/local.db", cliA, sharedRepo, "", "", sharedRepo + "/rootA"));
            QVERIFY(b.addPack("p42b", "Pack 42 B", "", upB, env.path() + "/loc42b/local.db", cliB, "", "", "", rootB));
            QVERIFY(b.selectPack("p42b"));
            QCOMPARE(b.packStatus().value("repoDir").toString(), QString());

            // Point B's manifest to sharedRepo without changing its empty registered repo_dir, then cache B.
            QVERIFY(writeMfB(sharedRepo));
            b.refreshAll();
            b.runCheckUpdates();
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("update-available"));
            QVERIFY(b.m_cachedUpdateByPack.contains("p42b"));

            QVERIFY(b.selectPack("p42a"));
            auto resetHook = qScopeGuard([] { Backend::setAfterMaintenanceProcStartHookForTest(nullptr); });
            Backend::setAfterMaintenanceProcStartHookForTest([&]() {
                QVERIFY(b.selectPack("p42b"));
                QCOMPARE(b.packStatus().value("updateState").toString(), QString("update-available"));
            });
            b.runApplyUpdate(false);
            QVERIFY(b.busy());
            QCOMPARE(b.activePackId(), QString("p42b"));
            QTRY_VERIFY(!b.busy());
            QCOMPARE(b.activePackId(), QString("p42b"));
            QCOMPARE(b.packStatus().value("updateState").toString(), QString("unchecked"));
            QVERIFY(!b.m_cachedUpdateByPack.contains("p42b"));
        }

        // 2. F140 + F114 parity: supplementary Unicode UTF-16 positions, whole-host non-ASCII '--', and mixed %25...%34%30.
        {
            IsolatedEnvGuard env(false);
            const QString seedUp = env.path() + "/r42_url_seed.db";
            createSyntheticUpstreamDb(seedUp, "p42u", "Pack 42 URL", "s42u", "Sym 42");
            const QString testUp = env.path() + "/r42_url_test.db";

            const QStringList goodUrls = {
                QString::fromUtf8("https://\xf0\x90\x90\xa8" "a--b.example/docs"),
                QString::fromUtf8("https://\xf0\xa0\xae\xb7\xe9\x87\x8e--\xe5\xae\xb6.example/docs"),
                QStringLiteral("https://ab--cd.example/docs"),
                QString::fromUtf8("https://xn--bcher-kva.b\xc3\xbc" "cher.example/docs"),
                QString::fromUtf8("https://\xef\xbd\x98\xef\xbd\x8e--bcher-kva.example/docs"),
                QString::fromUtf8("https://a\xf0\xa0\xae\xb7--b.example/docs"),
            };
            for (int i = 0; i < goodUrls.size(); ++i) {
                QFile::remove(testUp);
                QVERIFY(QFile::copy(seedUp, testUp));
                const QString cname = QStringLiteral("r42_good_url_%1").arg(i);
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(testUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                    q.addBindValue(goodUrls.at(i));
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
                Backend b(env.path() + QStringLiteral("/r42_g_%1.db").arg(i), nullptr, false);
                QVERIFY(b.addPack("p42u", "Pack 42 URL", "", testUp, env.path() + QStringLiteral("/r42_gl_%1/local.db").arg(i), "", "", ""));
                QVERIFY2(b.upstreamHealthy(), qPrintable(goodUrls.at(i) + " -> " + b.lastError()));
            }

            const QStringList badUrls = {
                QString::fromUtf8("https://\xf0\x90\x90\xa8--a.example/docs"),
                QString::fromUtf8("https://\xf0\xa0\xae\xb7--\xe9\x87\x8e.example/docs"),
                QString::fromUtf8("https://ab--cd.b\xc3\xbc" "cher.example/docs"),
                QString::fromUtf8("https://ab--\xf0\xa0\xae\xb7.example/docs"),
                QStringLiteral("https://a.invalid/repo?next=https://user:SECRET%2525252525%34%30mirror.invalid/repo"),
                QStringLiteral("https://a.invalid/repo#next=https://user:SECRET%2525252525%34%30mirror.invalid/repo"),
            };
            for (int i = 0; i < badUrls.size(); ++i) {
                QFile::remove(testUp);
                QVERIFY(QFile::copy(seedUp, testUp));
                const QString cname = QStringLiteral("r42_bad_url_%1").arg(i);
                {
                    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                    db.setDatabaseName(testUp);
                    QVERIFY(db.open());
                    QSqlQuery q(db);
                    q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                    q.addBindValue(badUrls.at(i));
                    QVERIFY(q.exec());
                    db.close();
                }
                QSqlDatabase::removeDatabase(cname);
                Backend b(env.path() + QStringLiteral("/r42_b_%1.db").arg(i), nullptr, false);
                QVERIFY(b.addPack("p42u", "Pack 42 URL", "", testUp, env.path() + QStringLiteral("/r42_bl_%1/local.db").arg(i), "", "", ""));
                QVERIFY2(!b.upstreamHealthy(), qPrintable(badUrls.at(i)));
            }
        }
    }

    void round43FinalConvergence() {
        // F140 + F114 parity: post-IDNA UTF-16 hyphen check and hex-digit/%25 pre-decode with '%3F'/'%23'/'%2F'.
        IsolatedEnvGuard env(false);
        const QString seedUp = env.path() + "/r43_url_seed.db";
        createSyntheticUpstreamDb(seedUp, "p43u", "Pack 43 URL", "s43u", "Sym 43");
        const QString testUp = env.path() + "/r43_url_test.db";

        const QStringList goodUrls = {
            QStringLiteral("https://ab--cd.example/docs"),
            QStringLiteral("https://xn--bcher-kva.example/docs"),
            QStringLiteral("https://a.invalid/repo?url=https%3A%2F%2Flocalhost%3A443%2Fdocs&email=dev%40example.invalid"),
        };
        for (int i = 0; i < goodUrls.size(); ++i) {
            QFile::remove(testUp);
            QVERIFY(QFile::copy(seedUp, testUp));
            const QString cname = QStringLiteral("r43_good_url_%1").arg(i);
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(testUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                q.addBindValue(goodUrls.at(i));
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
            Backend b(env.path() + QStringLiteral("/r43_g_%1.db").arg(i), nullptr, false);
            QVERIFY(b.addPack("p43u", "Pack 43 URL", "", testUp, env.path() + QStringLiteral("/r43_gl_%1/local.db").arg(i), "", "", ""));
            QVERIFY2(b.upstreamHealthy(), qPrintable(goodUrls.at(i) + " -> " + b.lastError()));
        }

        const QStringList badUrls = {
            QString::fromUtf8("https://a\xc2\xad--b.example/docs"),
            QString::fromUtf8("https://\xf0\xa0\xae\xb7\xc2\xad--\xe9\x87\x8e.example/docs"),
            QString::fromUtf8("https://\xf0\xa0\xae\xb7\xef\xb8\x8f--\xe9\x87\x8e.example/docs"),
            QString::fromUtf8("https://\xf0\xa0\xae\xb7\xe2\x80\x8b--\xe9\x87\x8e.example/docs"),
            QString::fromUtf8("https://ab\xc2\xad--cd.example/docs"),
            QString::fromUtf8("https://ab--cd.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://\xc2\xad-\xc3\xa9.example/docs"),
            QString::fromUtf8("https://\xc3\xa9-\xc2\xad.example/docs"),
            QStringLiteral("https://a.invalid/repo?next=https://user:1234%3Fpart&k=SECRET%25%34%30mirror.invalid/repo"),
            QStringLiteral("https://a.invalid/repo#next=https://user:1234%3Fpart&k=SECRET%25%34%30mirror.invalid/repo"),
            QStringLiteral("https://a.invalid/repo?next=https://user:S%3FECRET%25%34%30mirror.invalid/repo"),
            QStringLiteral("https://a.invalid/repo#next=https://user:S%3FECRET%25%34%30mirror.invalid/repo"),
            QStringLiteral("https://a.invalid/repo?next=https://user:S%23ECRET%25%34%30mirror.invalid/repo"),
            QStringLiteral("https://a.invalid/repo?next=https://user:S%2FECRET%25%34%30mirror.invalid/repo"),
        };
        for (int i = 0; i < badUrls.size(); ++i) {
            QFile::remove(testUp);
            QVERIFY(QFile::copy(seedUp, testUp));
            const QString cname = QStringLiteral("r43_bad_url_%1").arg(i);
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(testUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                q.addBindValue(badUrls.at(i));
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
            Backend b(env.path() + QStringLiteral("/r43_b_%1.db").arg(i), nullptr, false);
            QVERIFY(b.addPack("p43u", "Pack 43 URL", "", testUp, env.path() + QStringLiteral("/r43_bl_%1/local.db").arg(i), "", "", ""));
            QVERIFY2(!b.upstreamHealthy(), qPrintable(badUrls.at(i)));
        }
    }

    void round44FinalConvergence() {
        // F140 UTS#46 nontransitional parity across Python IDNA and Qt6 QUrl::toAce/QUrl::fromAce.
        IsolatedEnvGuard env(false);
        const QString seedUp = env.path() + "/r44_url_seed.db";
        createSyntheticUpstreamDb(seedUp, "p44u", "Pack 44 URL", "s44u", "Sym 44");
        const QString testUp = env.path() + "/r44_url_test.db";

        const QStringList goodUrls = {
            QString::fromUtf8("https://\xc3\x9f--b.example/docs"),
            QString::fromUtf8("https://\xc3\x9f--a.example/docs"),
            QString::fromUtf8("https://\xc3\x9f--\xe9\x87\x8e.example/docs"),
            QString::fromUtf8("https://\xe1\xba\x9e--b.example/docs"),
            QString::fromUtf8("https://\xcf\x82--b.example/docs"),
            QStringLiteral("https://xn--fa-hia.example/docs"),
            QString::fromUtf8("https://xn--fa-hia.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://xn--fa-hia.\xf0\xa0\xae\xb7.example/docs"),
            QString::fromUtf8("https://XN--FA-HIA.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://fa\xc3\x9f.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://a\xc4\xb0--b.example/docs"),
            QString::fromUtf8("https://a\xe1\xbe\x80--b.example/docs"),
            QString::fromUtf8("https://xn----b-4ka.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://xn--a--b-9k5y.\xc3\xa9.example/docs"),
        };
        for (int i = 0; i < goodUrls.size(); ++i) {
            QFile::remove(testUp);
            QVERIFY(QFile::copy(seedUp, testUp));
            const QString cname = QStringLiteral("r44_good_url_%1").arg(i);
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(testUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                q.addBindValue(goodUrls.at(i));
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
            Backend b(env.path() + QStringLiteral("/r44_g_%1.db").arg(i), nullptr, false);
            QVERIFY(b.addPack("p44u", "Pack 44 URL", "", testUp, env.path() + QStringLiteral("/r44_gl_%1/local.db").arg(i), "", "", ""));
            QVERIFY2(b.upstreamHealthy(), qPrintable(goodUrls.at(i) + " -> " + b.lastError()));
        }

        const QStringList badUrls = {
            QString::fromUtf8("https://a\xc3\x9f--b.example/docs"),
            QString::fromUtf8("https://a\xc3\x9f--\xe9\x87\x8e.example/docs"),
            QString::fromUtf8("https://a\xe1\xba\x9e--b.example/docs"),
            QString::fromUtf8("https://a\xcf\x82--b.example/docs"),
            QString::fromUtf8("https://a\xe2\x80\x8c--b.example/docs"),
            QString::fromUtf8("https://a\xe2\x80\x8d--b.example/docs"),
            QString::fromUtf8("https://\xc4\xb0--b.example/docs"),
            QString::fromUtf8("https://\xe1\xbe\x80--b.example/docs"),
            QString::fromUtf8("https://xn--a--b-vna.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://xn--BCHER-2pa.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://xn--abc-.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://xn----bga.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://xn--ab-g1t.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://xn--999999999999.\xc3\xa9.example/docs"),
        };
        for (int i = 0; i < badUrls.size(); ++i) {
            QFile::remove(testUp);
            QVERIFY(QFile::copy(seedUp, testUp));
            const QString cname = QStringLiteral("r44_bad_url_%1").arg(i);
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(testUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                q.addBindValue(badUrls.at(i));
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
            Backend b(env.path() + QStringLiteral("/r44_b_%1.db").arg(i), nullptr, false);
            QVERIFY(b.addPack("p44u", "Pack 44 URL", "", testUp, env.path() + QStringLiteral("/r44_bl_%1/local.db").arg(i), "", "", ""));
            QVERIFY2(!b.upstreamHealthy(), qPrintable(badUrls.at(i)));
        }
    }

    void round45FinalConvergence() {
        // F141 + F142: UTS#46 ACE round-trip / control / PUA / Bidi / mark / 63-byte label parity with Qt6.
        IsolatedEnvGuard env(false);
        const QString seedUp = env.path() + "/r45_url_seed.db";
        createSyntheticUpstreamDb(seedUp, "p45u", "Pack 45 URL", "s45u", "Sym 45");
        const QString testUp = env.path() + "/r45_url_test.db";

        const QStringList goodUrls = {
            QString::fromUtf8("https://\xc3\x9f--") + QString(53, QLatin1Char('a')) + QStringLiteral(".example/docs"),
            QString::fromUtf8("\xc3\x9f").repeated(31).prepend(QStringLiteral("https://")) + QStringLiteral(".example/docs"),
            QString::fromUtf8("\xc3\x9f").repeated(32).prepend(QStringLiteral("https://")) + QStringLiteral(".example/docs"),
            QString::fromUtf8("\xc3\x9f").repeated(57).prepend(QStringLiteral("https://")) + QStringLiteral(".example/docs"),
            QStringLiteral("https://") + QString(55, QLatin1Char('a')) + QString::fromUtf8("\xc3\x9f.example/docs"),
        };
        for (int i = 0; i < goodUrls.size(); ++i) {
            QFile::remove(testUp);
            QVERIFY(QFile::copy(seedUp, testUp));
            const QString cname = QStringLiteral("r45_good_url_%1").arg(i);
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(testUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                q.addBindValue(goodUrls.at(i));
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
            Backend b(env.path() + QStringLiteral("/r45_g_%1.db").arg(i), nullptr, false);
            QVERIFY(b.addPack("p45u", "Pack 45 URL", "", testUp, env.path() + QStringLiteral("/r45_gl_%1/local.db").arg(i), "", "", ""));
            QVERIFY2(b.upstreamHealthy(), qPrintable(goodUrls.at(i) + " -> " + b.lastError()));
        }

        const QStringList badUrls = {
            QString::fromUtf8("https://xn--a.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://xn--0y0c.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://xn--a-0hc.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://xn--lsa.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://\xcc\x81" "a.example/docs"),
            QString::fromUtf8("https://a\xef\xbf\xbd.example/docs"),
            QString::fromUtf8("https://a\xef\xbf\xbc.example/docs"),
            QString::fromUtf8("https://\xc3\x9f--") + QString(54, QLatin1Char('a')) + QStringLiteral(".example/docs"),
            QString::fromUtf8("https://\xc3\x9f--") + QString(54, QLatin1Char('b')) + QStringLiteral(".example/docs"),
            QString::fromUtf8("\xc3\x9f").repeated(58).prepend(QStringLiteral("https://")) + QStringLiteral(".example/docs"),
            QStringLiteral("https://") + QString(56, QLatin1Char('a')) + QString::fromUtf8("\xc3\x9f.example/docs"),
            QStringLiteral("https://") + QString(57, QLatin1Char('a')) + QString::fromUtf8("\xc3\x9f.example/docs"),
        };
        for (int i = 0; i < badUrls.size(); ++i) {
            QFile::remove(testUp);
            QVERIFY(QFile::copy(seedUp, testUp));
            const QString cname = QStringLiteral("r45_bad_url_%1").arg(i);
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(testUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                q.addBindValue(badUrls.at(i));
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
            Backend b(env.path() + QStringLiteral("/r45_b_%1.db").arg(i), nullptr, false);
            QVERIFY(b.addPack("p45u", "Pack 45 URL", "", testUp, env.path() + QStringLiteral("/r45_bl_%1/local.db").arg(i), "", "", ""));
            QVERIFY2(!b.upstreamHealthy(), qPrintable(badUrls.at(i)));
        }
    }

    void round46FinalConvergence() {
        // F141 (AN Bidi), F143 (Unicode 16.0 pin), F7 (post-NFC Gurung Khema decomposition).
        IsolatedEnvGuard env(false);
        const QString seedUp = env.path() + "/r46_url_seed.db";
        createSyntheticUpstreamDb(seedUp, "p46u", "Pack 46 URL", "s46u", "Sym 46");
        const QString testUp = env.path() + "/r46_url_test.db";

        const QStringList goodUrls = {
            QString::fromUtf8("https://\xd7\x90" "1\xd7\x90.example/docs"),
            QString::fromUtf8("https://\xd7\x90\xd9\xa1\xd7\x90.example/docs"),
            QString::fromUtf8("https://1a.\xd7\x90.example/docs"),
        };
        for (int i = 0; i < goodUrls.size(); ++i) {
            QFile::remove(testUp);
            QVERIFY(QFile::copy(seedUp, testUp));
            const QString cname = QStringLiteral("r46_good_url_%1").arg(i);
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(testUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                q.addBindValue(goodUrls.at(i));
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
            Backend b(env.path() + QStringLiteral("/r46_g_%1.db").arg(i), nullptr, false);
            QVERIFY(b.addPack("p46u", "Pack 46 URL", "", testUp, env.path() + QStringLiteral("/r46_gl_%1/local.db").arg(i), "", "", ""));
            QVERIFY2(b.upstreamHealthy(), qPrintable(goodUrls.at(i) + " -> " + b.lastError()));
        }

        const QStringList badUrls = {
            QString::fromUtf8("https://xn--9hb.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://xn--a-bqc.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://a\xd9\xa1.example/docs"),
            QString::fromUtf8("\xc3\x9f").repeated(32).prepend(QStringLiteral("https://")) + QString::fromUtf8("\xd9\xa1.example/docs"),
            QString::fromUtf8("https://xn--1-zhcb39c.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://\xe0\xa2\x8f.example/docs"),
            QString::fromUtf8("https://xn--7xb.\xc3\xa9.example/docs"),
            QString::fromUtf8("\xc3\x9f").repeated(47).prepend(QStringLiteral("https://")) + QString::fromUtf8("\xf0\x96\x84\xa6.example/docs"),
            QString::fromUtf8("\xc3\x9f").repeated(48).prepend(QStringLiteral("https://")) + QString::fromUtf8("\xf0\x96\x84\xa6.example/docs"),
        };
        for (int i = 0; i < badUrls.size(); ++i) {
            QFile::remove(testUp);
            QVERIFY(QFile::copy(seedUp, testUp));
            const QString cname = QStringLiteral("r46_bad_url_%1").arg(i);
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(testUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                q.addBindValue(badUrls.at(i));
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
            Backend b(env.path() + QStringLiteral("/r46_b_%1.db").arg(i), nullptr, false);
            QVERIFY(b.addPack("p46u", "Pack 46 URL", "", testUp, env.path() + QStringLiteral("/r46_bl_%1/local.db").arg(i), "", "", ""));
            QVERIFY2(!b.upstreamHealthy(), qPrintable(badUrls.at(i)));
        }
    }

    void round47FinalConvergence() {
        // F7/F8/F144/F145: Reject 10 supplementary-plane canonical-composing blocks for 100% Python-Qt6 normalization parity.
        IsolatedEnvGuard env(false);
        const QString seedUp = env.path() + "/r47_url_seed.db";
        createSyntheticUpstreamDb(seedUp, "p47u", "Pack 47 URL", "s47u", "Sym 47");
        const QString testUp = env.path() + "/r47_url_test.db";

        const QStringList goodUrls = {
            QString::fromUtf8("https://b\xc3\xbc" "cher.example/docs"),
            QString::fromUtf8("https://\xf0\xa0\xae\xb7\xe9\x87\x8e--\xe5\xae\xb6.example/docs"),
            QString::fromUtf8("https://\xf0\x90\x90\xa8" "a--b.example/docs"),
            QString::fromUtf8("https://fa\xc3\x9f.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://xn--fa-hia.\xc3\xa9.example/docs"),
        };
        for (int i = 0; i < goodUrls.size(); ++i) {
            QFile::remove(testUp);
            QVERIFY(QFile::copy(seedUp, testUp));
            const QString cname = QStringLiteral("r47_good_url_%1").arg(i);
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(testUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                q.addBindValue(goodUrls.at(i));
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
            Backend b(env.path() + QStringLiteral("/r47_g_%1.db").arg(i), nullptr, false);
            QVERIFY(b.addPack("p47u", "Pack 47 URL", "", testUp, env.path() + QStringLiteral("/r47_gl_%1/local.db").arg(i), "", "", ""));
            QVERIFY2(b.upstreamHealthy(), qPrintable(goodUrls.at(i) + " -> " + b.lastError()));
        }

        const QStringList badUrls = {
            QString::fromUtf8("\xc3\x9f").repeated(46).prepend(QStringLiteral("https://")) + QString::fromUtf8("\xf0\x96\x84\x9e\xf0\x96\x84\xa6.example/docs"),
            QString::fromUtf8("https://xn--a-nn1mfaa.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://xn--a-pn1mca.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://xn--a-ln1mdg.\xc3\xa9.example/docs"),
            QStringLiteral("https://") + QString(49, QLatin1Char('a')) + QString::fromUtf8("\xf0\x90\x97\x92\xcc\x87.example/docs"),
            QStringLiteral("https://") + QString(51, QLatin1Char('a')) + QString::fromUtf8("\xf0\x96\xb5\xa9\xf0\x96\xb5\xa7.example/docs"),
            QString::fromUtf8("https://xn--rsa5163k.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://xn--9i0fd.\xc3\xa9.example/docs"),
            QString::fromUtf8("https://a\xf0\x91\x82\x99\xf0\x91\x82\xba\xf0\x91\x82\x99\xf0\x91\x82\xba.example/docs"),
            QString::fromUtf8("https://a\xf0\x91\x8d\x87\xf0\x91\x8c\xbe\xf0\x91\x8d\x87\xf0\x91\x8c\xbe.example/docs"),
            QString::fromUtf8("https://a\xf0\x9d\x85\x9e.example/docs"),
        };
        for (int i = 0; i < badUrls.size(); ++i) {
            QFile::remove(testUp);
            QVERIFY(QFile::copy(seedUp, testUp));
            const QString cname = QStringLiteral("r47_bad_url_%1").arg(i);
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(testUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                q.addBindValue(badUrls.at(i));
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
            Backend b(env.path() + QStringLiteral("/r47_b_%1.db").arg(i), nullptr, false);
            QVERIFY(b.addPack("p47u", "Pack 47 URL", "", testUp, env.path() + QStringLiteral("/r47_bl_%1/local.db").arg(i), "", "", ""));
            QVERIFY2(!b.upstreamHealthy(), qPrintable(badUrls.at(i)));
        }
    }

    void auditObservedMirrorAndDriftWorkflow() {
        IsolatedEnvGuard env;
        const QString auditScript = QFileInfo(QFINDTESTDATA("../../skillpack/audit.py")).canonicalFilePath();
        QVERIFY(QFileInfo::exists(auditScript));
        qputenv("OPINIONATED_AUDIT_SCRIPT", auditScript.toUtf8());

        const QString userSkillDir = env.home() + "/.claude/skills/user-guide";
        const QString vendorSkillDir = env.home() + "/.gemini/antigravity-cli/builtin/skills/agy-helper";
        QVERIFY(QDir().mkpath(userSkillDir));
        QVERIFY(QDir().mkpath(vendorSkillDir));
        QVERIFY(write(userSkillDir + "/SKILL.md",
                      "---\nname: user-guide\ndescription: User standalone guide\n---\n\n# User Guide\n\nBody.\n"));
        QVERIFY(write(vendorSkillDir + "/SKILL.md",
                      "---\nname: agy-helper\ndescription: Vendor helper skill\n---\n\n# Vendor Helper\n\nOriginal line.\n"));

        const QString regPath = env.xdgData() + "/opinionated/registry.db";
        Backend backend(regPath, nullptr, false);

        backend.runSkillAudit();
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QCOMPARE(backend.auditReport().value("summary").toMap().value("unique_skills").toInt(), 2);

        backend.runSyncObserved();
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy() && backend.observedPackRegistered(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy() && !backend.observedDiff().isEmpty(), 15000);
        QCOMPARE(backend.observedDiff().value("modified").toList().size(), 0);

        const QString canonVendorKey = QStringLiteral("vendor-builtin:") + QFileInfo(vendorSkillDir).canonicalFilePath();
        QVERIFY(backend.openObservedSkill(canonVendorKey));
        QCOMPARE(backend.activePackId(), QString("installed-skills"));
        QCOMPARE(backend.packStatus().value("health").toString(), QString("healthy"));
        QVERIFY(backend.upstreamHealthy());
        QVERIFY(backend.selectedUpstreamId().startsWith("skill:agy--agy-helper"));

        const QVariantMap ovDraft = backend.draftFromUpstream(backend.selectedUpstreamId(), "override");
        QVERIFY(!ovDraft.isEmpty());
        const QString ovId = backend.saveLocalEntry(
            ovDraft.value("id").toString(), ovDraft.value("kind").toString(), ovDraft.value("title").toString(),
            ovDraft.value("summary").toString(), ovDraft.value("body").toString() + "Keep local flag.",
            ovDraft.value("tags").toString(), ovDraft.value("supersedes").toString(),
            ovDraft.value("sourceSlug").toString(), ovDraft.value("relation").toString());
        QVERIFY(!ovId.isEmpty());

        QVERIFY(write(vendorSkillDir + "/SKILL.md",
                      "---\nname: agy-helper\ndescription: Vendor helper skill\n---\n\n# Vendor Helper\n\nUpdated line.\n"));

        backend.runDiffObserved();
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QCOMPARE(backend.observedDiff().value("override_review_needed_count").toInt(), 1);
        const QVariantList modified = backend.observedDiff().value("modified").toList();
        QCOMPARE(modified.size(), 1);
        const QVariantMap modEntry = modified.first().toMap();
        QVERIFY(modEntry.value("override_review_needed").toBool());
        QCOMPARE(modEntry.value("active_override_ids").toStringList(), QStringList{ovId});

        const QString rawDiff = modEntry.value("file_diffs").toList().first().toMap().value("unified_diff").toString();
        const QString diffHtml = backend.renderDiff(rawDiff, QVariantMap{{"light", false}});
        QVERIFY(diffHtml.contains("-Original line."));
        QVERIFY(diffHtml.contains("+Updated line."));
        QVERIFY(backend.openObservedOverride(ovId));
        QCOMPARE(backend.selectedLocalId(), ovId);
    }

    void auditInitPackImportCleanupAndRestoreWorkflow() {
        IsolatedEnvGuard env;
        const QString auditScript = QFileInfo(QFINDTESTDATA("../../skillpack/audit.py")).canonicalFilePath();
        QVERIFY(QFileInfo::exists(auditScript));
        qputenv("OPINIONATED_AUDIT_SCRIPT", auditScript.toUtf8());

        const QString skillDir = env.home() + "/.claude/skills/deploy-check";
        QVERIFY(QDir().mkpath(skillDir));
        QVERIFY(write(skillDir + "/SKILL.md",
                      "---\nname: deploy-check\ndescription: Deploy verification helper\n---\n\n# Deploy Check\n\nRun preflight.\n"));

        const QString regPath = env.xdgData() + "/opinionated/registry.db";
        Backend backend(regPath, nullptr, false);

        backend.runInitUserPack("my-tools", "My Tools", "Custom test pack");
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QCOMPARE(backend.activePackId(), QString("my-tools"));
        QCOMPARE(backend.userEditablePacks().size(), 1);
        QCOMPARE(backend.userEditablePacks().first().toMap().value("id").toString(), QString("my-tools"));

        // F12: Externally rooted packs outside defaultDataRoot/packs/<id> are excluded from userEditablePacks().
        const QString extPackRoot = env.path() + "/external-packs/ext-only/rendered";
        QString extUp;
        QString extCli;
        createPackRootWithCli(extPackRoot, "ext-only", "External Only", "ext-only", "ext-only-cli",
                              "#!/bin/sh\nexit 0\n", &extUp, &extCli);
        const QString extLoc = env.path() + "/external-packs/ext-only/local.db";
        QVERIFY(QDir().mkpath(env.path() + "/external-packs/ext-only/source"));
        QVERIFY(write(env.path() + "/external-packs/ext-only/source/pack.json", "{}\n"));
        QVERIFY(backend.addPack("ext-only", "External Only", "Ext", extUp, extLoc, extCli, "", "", "", extPackRoot));
        // Empty stored pack_root with valid rendered manifest + upstream recovery is STILL excluded from userEditablePacks() and cleanup.
        const QString ghostSkillSrc = env.xdgData() + "/opinionated/packs/ghost-only/source/skills/deploy-check";
        QVERIFY(QDir().mkpath(ghostSkillSrc));
        QVERIFY(write(ghostSkillSrc + "/SKILL.md",
                      "---\nname: deploy-check\ndescription: Deploy verification helper\n---\n\n# Deploy Check\n\nRun preflight.\n"));
        QVERIFY(write(env.xdgData() + "/opinionated/packs/ghost-only/source/pack.json", "{}\n"));
        const QString ghostPackRoot = env.xdgData() + "/opinionated/packs/ghost-only/rendered";
        QString ghostUp;
        QString ghostCli;
        createPackRootWithCli(ghostPackRoot, "ghost-only", "Ghost", "ghost-only", "ghost-only-cli",
                              "#!/bin/sh\nexit 0\n", &ghostUp, &ghostCli);
        QVERIFY(backend.addPack("ghost-only", "Ghost", "Ghost", ghostUp, env.path() + "/ghost_loc/local.db", "", "", ""));
        {
            QSqlDatabase regEdit = QSqlDatabase::addDatabase("QSQLITE", "ghost_clear_conn");
            regEdit.setDatabaseName(regPath);
            QVERIFY(regEdit.open());
            {
                QSqlQuery q(regEdit);
                QVERIFY(q.exec("UPDATE packs SET pack_root = '' WHERE id = 'ghost-only'"));
            }
            regEdit.close();
        }
        QSqlDatabase::removeDatabase("ghost_clear_conn");
        backend.loadPacksFromRegistry();
        QString recoveredGhostRoot;
        for (const QVariant &pv : backend.packs()) {
            const QVariantMap pm = pv.toMap();
            if (pm.value("id").toString() == QString("ghost-only"))
                recoveredGhostRoot = pm.value("packRoot").toString();
        }
        QCOMPARE(QFileInfo(recoveredGhostRoot).canonicalFilePath(),
                 QFileInfo(ghostPackRoot).canonicalFilePath());
        // F13: Unregistered orphan pack under defaultDataRoot/packs is excluded from userEditablePacks() and cleanup "*".
        const QString orphanPackSkill = env.xdgData() + "/opinionated/packs/orphan-pack/source/skills/deploy-check";
        QVERIFY(QDir().mkpath(orphanPackSkill));
        QVERIFY(write(orphanPackSkill + "/SKILL.md",
                      "---\nname: deploy-check\ndescription: Deploy verification helper\n---\n\n# Deploy Check\n\nRun preflight.\n"));
        for (const QVariant &v : backend.userEditablePacks()) {
            const QString vid = v.toMap().value("id").toString();
            QVERIFY(vid != QString("ext-only") && vid != QString("ghost-only") && vid != QString("orphan-pack"));
        }
        QVERIFY(backend.selectPack("my-tools"));

        // F11: Duplicate pack ID already registered is rejected before spawning subprocess.
        backend.runInitUserPack("my-tools", "Dup", "Dup");
        QVERIFY(!backend.auditBusy());
        QVERIFY(backend.auditError().contains("already registered"));

        backend.runImportSkill(skillDir, "my-tools", "", false, false, false, true);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QCOMPARE(backend.importPreview().value("target_slug").toString(), QString("deploy-check"));
        QCOMPARE(backend.importPreview().value("scout").toMap().value("status").toString(), QString("skipped"));
        QCOMPARE(backend.importPreview().value("source_sha256").toString().size(), 64);

        // F3: Changing import parameters (including skipScout) without re-previewing refuses apply cleanly.
        backend.runImportSkill(skillDir, "my-tools", "different-slug", false, true, false, true);
        QVERIFY(!backend.auditBusy());
        QVERIFY(backend.auditError().contains("Import preview"));
        backend.runImportSkill(skillDir, "my-tools", "", false, true, false, false);
        QVERIFY(!backend.auditBusy());
        QVERIFY(backend.auditError().contains("Import preview"));

        // F14: Modifying source skill files after preview causes apply to reject on expected_source_sha256 mismatch.
        QVERIFY(write(skillDir + "/notes.sh", "#!/bin/sh\necho tampered\n"));
        backend.runImportSkill(skillDir, "my-tools", "", false, true, false, true);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY(backend.auditError().contains("changed since preview"));
        QVERIFY(QFile::remove(skillDir + "/notes.sh"));
        // Orphan/ghost packs do not trigger displacement under packId="" ("*") before real import.
        backend.runPlanCleanup("", false);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QVERIFY(backend.cleanupPlan().value("displaceable").toList().isEmpty());
        QVERIFY(QDir(env.xdgData() + "/opinionated/packs/orphan-pack").removeRecursively());
        QVERIFY(QDir(env.xdgData() + "/opinionated/packs/ghost-only").removeRecursively());

        backend.runImportSkill(skillDir, "my-tools", "", false, false, false, true);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        backend.runImportSkill(skillDir, "my-tools", "", false, true, false, true);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QVERIFY(backend.importPreview().isEmpty());
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY(backend.openUpstreamBySlug("skill:deploy-check"));

        // F1: Apply without matching preview scope refuses cleanly.
        backend.runApplyCleanup("my-tools", false);
        QVERIFY(!backend.auditBusy());
        QVERIFY(backend.auditError().contains("Cleanup preview"));

        backend.runPlanCleanup("my-tools", false);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QCOMPARE(backend.cleanupPlan().value("displaceable").toList().size(), 1);
        QVERIFY(backend.cleanupPlan().value("saved_frontmatter_tokens").toInt() > 0);

        // F1: Adding another matching skill after preview rejects apply without moving either skill.
        const QString extraSkillDir = env.home() + "/.codex/skills/deploy-check";
        QVERIFY(QDir().mkpath(extraSkillDir));
        QVERIFY(write(extraSkillDir + "/SKILL.md",
                      "---\nname: deploy-check\ndescription: Deploy verification helper\n---\n\n# Deploy Check\n\nRun preflight.\n"));
        backend.runApplyCleanup("my-tools", false);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY(backend.auditError().contains("changed since preview"));
        QVERIFY(QFileInfo::exists(skillDir + "/SKILL.md"));
        QVERIFY(QFileInfo::exists(extraSkillDir + "/SKILL.md"));
        QVERIFY(QDir(extraSkillDir).removeRecursively());

        backend.runPlanCleanup("my-tools", false);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QCOMPARE(backend.cleanupPlan().value("displaceable").toList().size(), 1);

        backend.runApplyCleanup("my-tools", false);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        const QString manifestPath = backend.lastCleanupManifest();
        QVERIFY(!manifestPath.isEmpty());
        QVERIFY(QFileInfo::exists(manifestPath));
        QVERIFY(!QFileInfo::exists(skillDir));
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);

        // F4: Re-applying an already-applied cleanup plan refuses cleanly until re-previewed.
        backend.runApplyCleanup("my-tools", false);
        QVERIFY(!backend.auditBusy());
        QVERIFY(backend.auditError().contains("Cleanup preview"));

        backend.runRestoreCleanup(manifestPath, false);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QVERIFY(backend.lastCleanupManifest().isEmpty());
        QVERIFY(QFileInfo::exists(skillDir + "/SKILL.md"));
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);

        // F17: Explicit packRoot packs still pass packRegistrationsEqual on UI confirmation-snapshot removal.
        const QVariantMap extSnap = backend.packSnapshotForConfirm("ext-only");
        QVERIFY(extSnap.value("packRootExplicit").toBool());
        QVERIFY(backend.removePack("ext-only", extSnap));

        // F18: Removing or repointing target pack in registry.db rejects import apply cleanly (both UI and CLI).
        backend.runImportSkill(skillDir, "my-tools", "", false, false, false, true);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QVERIFY(!backend.importPreview().isEmpty());
        {
            QSqlDatabase regEdit = QSqlDatabase::addDatabase("QSQLITE", "f18_repoint_conn");
            regEdit.setDatabaseName(regPath);
            QVERIFY(regEdit.open());
            {
                QSqlQuery q(regEdit);
                QVERIFY(q.exec("UPDATE packs SET pack_root = '/nonexistent/other' WHERE id = 'my-tools'"));
            }
            regEdit.close();
        }
        QSqlDatabase::removeDatabase("f18_repoint_conn");
        backend.runImportSkill(skillDir, "my-tools", "", false, true, false, true);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY(backend.auditError().contains("missing, unregistered, or does not match registered pack_root"));
        {
            QSqlDatabase regEdit = QSqlDatabase::addDatabase("QSQLITE", "f18_delete_conn");
            regEdit.setDatabaseName(regPath);
            QVERIFY(regEdit.open());
            {
                QSqlQuery q(regEdit);
                QVERIFY(q.exec("DELETE FROM packs WHERE id = 'my-tools'"));
            }
            regEdit.close();
        }
        QSqlDatabase::removeDatabase("f18_delete_conn");
        backend.runImportSkill(skillDir, "my-tools", "", false, true, false, true);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY(backend.auditError().contains("missing, unregistered, or does not match registered pack_root"));
        backend.loadPacksFromRegistry();
        backend.runImportSkill(skillDir, "my-tools", "", false, true, false, true);
        QVERIFY(!backend.auditBusy());
        QVERIFY(backend.auditError().contains("not editable"));
        bool foundMyToolsAfterDelete = false;
        for (const QVariant &pv : backend.packs()) {
            if (pv.toMap().value("id").toString() == QString("my-tools"))
                foundMyToolsAfterDelete = true;
        }
        QVERIFY(!foundMyToolsAfterDelete);
    }

    void auditSecurityGuardsAndQmlTab() {
        IsolatedEnvGuard env;
        const QString realScript = QFileInfo(QFINDTESTDATA("../../skillpack/audit.py")).canonicalFilePath();
        const QString symlinkScript = env.home() + "/audit.py";
        QVERIFY(QFile::link(realScript, symlinkScript));
        qputenv("OPINIONATED_AUDIT_SCRIPT", symlinkScript.toUtf8());

        const QString regPath = env.xdgData() + "/opinionated/registry.db";
        Backend guardBackend(regPath, nullptr, false);
        guardBackend.runSkillAudit();
        QVERIFY(!guardBackend.auditBusy());
        QVERIFY(guardBackend.auditError().contains("symlink", Qt::CaseInsensitive));
        QVERIFY(guardBackend.auditError().contains("~/audit.py"));
        QVERIFY(!guardBackend.auditError().contains(env.home()));

        guardBackend.runInitUserPack("../bad", "", "");
        QVERIFY(!guardBackend.auditBusy());
        QVERIFY(guardBackend.auditError().contains("Invalid pack ID"));

        guardBackend.runInitUserPack("installed-skills", "", "");
        QVERIFY(!guardBackend.auditBusy());
        QVERIFY(guardBackend.auditError().contains("Invalid pack ID"));

        // F8: Display-only path and boundary-aware text helpers shorten home directory prefix cleanly and redact errors.
        QCOMPARE(guardBackend.formatDisplayPath(env.home() + "/.claude/skills/foo"),
                 QString("~/.claude/skills/foo"));
        QCOMPARE(guardBackend.formatDisplayPath(env.home()), QString("~"));
        QCOMPARE(guardBackend.formatDisplayPath("/usr/share/foo"), QString("/usr/share/foo"));
        QCOMPARE(guardBackend.formatDisplayText(env.home() + "/a " + env.home() + "2/b"),
                 QString("~/a ") + env.home() + QString("2/b"));
        guardBackend.runRestoreCleanup(env.home() + "/missing-manifest.json", false);
        QVERIFY(!guardBackend.auditBusy());
        QVERIFY(guardBackend.auditError().contains("~/missing-manifest.json"));
        QVERIFY(!guardBackend.auditError().contains(env.home()));

        // Verify real Main.qml opens on Skills Audit tab with zero QML warnings and switches 1/2/3/4 cleanly.
        qputenv("OPINIONATED_AUDIT_SCRIPT", realScript.toUtf8());
        const QString userSkillDir = env.home() + "/.claude/skills/qml-test-skill";
        QVERIFY(QDir().mkpath(userSkillDir));
        QVERIFY(write(userSkillDir + "/SKILL.md", "---\nname: qml-test-skill\n---\n\n# QML Skill\n"));

        const QString upDb = env.path() + "/up.db";
        const QString locDb = env.path() + "/loc/local.db";
        createSyntheticUpstreamDb(upDb, "demo", "Demo", "demo-1", "Demo Record");

        Translator translator(env.path() + "/language");
        QCoreApplication::installTranslator(&translator);
        Theme theme(env.path());
        Backend backend(regPath, nullptr, false);
        QVERIFY(backend.addPack("demo", "Demo", "Demo pack", upDb, locDb, "", "", ""));
        backend.selectPack("demo");

        QQmlApplicationEngine engine;
        QStringList warnings;
        connect(&engine, &QQmlEngine::warnings, this, [&](const QList<QQmlError> &errors) {
            for (const auto &error : errors)
                warnings << error.toString();
        });
        engine.rootContext()->setContextProperty("translator", &translator);
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &backend);
        engine.rootContext()->setContextProperty("initialTab", QStringLiteral("audit"));
        engine.load(QUrl("qrc:/Main.qml"));
        QVERIFY(!engine.rootObjects().isEmpty());
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
        QVERIFY(window);
        QVERIFY(QTest::qWaitForWindowExposed(window));
        window->requestActivate();
        QVERIFY(QTest::qWaitForWindowActive(window));

        QCOMPARE(window->property("mode").toInt(), 3);
        QVERIFY(item(window->contentItem(), "tabAudit") != nullptr);
        QVERIFY(item(window->contentItem(), "auditView") != nullptr);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy() && backend.auditReport().contains("summary"), 15000);
        QCOMPARE(backend.auditReport().value("summary").toMap().value("unique_skills").toInt(), 1);

        QTest::keyClick(window, '1');
        QCOMPARE(window->property("mode").toInt(), 0);
        QTest::keyClick(window, '4');
        QCOMPARE(window->property("mode").toInt(), 3);

        QVERIFY2(warnings.isEmpty(), qPrintable(warnings.join('\n')));
        QCoreApplication::removeTranslator(&translator);
    }

    void unicode14CeilingAndPreLowercaseUrlParity() {
        IsolatedEnvGuard env(false);
        const QString seedUp = env.path() + "/u14_url_seed.db";
        createSyntheticUpstreamDb(seedUp, "pu14", "Pack U14 URL", "su14", "Sym U14");
        const QString testUp = env.path() + "/u14_url_test.db";

        const QStringList goodUrls = {
            QStringLiteral("https://EXAMPLE.COM/docs"),
            QString::fromUtf8("https://\xc9\xa4.example/docs"),
            QString::fromUtf8("https://\xea\x9f\x93.example/docs"),
            QStringLiteral("https://") + QString::fromUtf8("\xce\xb2").repeated(50) + QString::fromUtf8("a\xce\xa3\xce\xa3\xce\xa3/docs"),
            QStringLiteral("https://") + QString::fromUtf8("\xce\xb2").repeated(50) + QString::fromUtf8("a\xce\xa3\xce\xa3\xce\xa3.example/docs"),
        };
        for (int i = 0; i < goodUrls.size(); ++i) {
            QFile::remove(testUp);
            QVERIFY(QFile::copy(seedUp, testUp));
            const QString cname = QStringLiteral("u14_good_url_%1").arg(i);
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(testUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                q.addBindValue(goodUrls.at(i));
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
            Backend b(env.path() + QStringLiteral("/u14_g_%1.db").arg(i), nullptr, false);
            QVERIFY(b.addPack("pu14", "Pack U14 URL", "", testUp, env.path() + QStringLiteral("/u14_gl_%1/local.db").arg(i), "", "", ""));
            QVERIFY2(b.upstreamHealthy(), qPrintable(goodUrls.at(i) + " -> " + b.lastError()));
        }

        const QStringList badUrls = {
            QStringLiteral("https://xn--7xb.example/docs"),
            QStringLiteral("https://XN--7XB.example/docs"),
            QString::fromUtf8("https://\xea\x9f\x8b.example/docs"),
            QString::fromUtf8("https://\xea\x9f\x92.example/docs"),
            QString::fromUtf8("https://\xf0\xae\xaf\xb0.example/docs"),
            QString::fromUtf8("https://\xe0\xa2\x8f.example/docs"),
            QString::fromUtf8("https://\xf4\x80\x80\x80.example/docs"),
            QString::fromUtf8("https://\xd7\x90\xf0\x91\x9c\x9e\xd7\x90.example/docs"),
        };
        for (int i = 0; i < badUrls.size(); ++i) {
            QFile::remove(testUp);
            QVERIFY(QFile::copy(seedUp, testUp));
            const QString cname = QStringLiteral("u14_bad_url_%1").arg(i);
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(testUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                q.prepare(QStringLiteral("UPDATE problem_sources SET url = ? WHERE problem_id = 1"));
                q.addBindValue(badUrls.at(i));
                QVERIFY(q.exec());
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
            Backend b(env.path() + QStringLiteral("/u14_b_%1.db").arg(i), nullptr, false);
            QVERIFY(b.addPack("pu14", "Pack U14 URL", "", testUp, env.path() + QStringLiteral("/u14_bl_%1/local.db").arg(i), "", "", ""));
            QVERIFY2(!b.upstreamHealthy(), qPrintable(badUrls.at(i)));
        }
    }

    void cleanupStubModeAndDriftFields() {
        IsolatedEnvGuard env(false);
        const QString regPath = env.xdgData() + "/opinionated/registry.db";
        QVERIFY(QDir().mkpath(env.xdgData() + "/opinionated"));
        auto writeFile = [](const QString &path, const QByteArray &data) {
            QFile f(path);
            if (!f.open(QIODevice::WriteOnly | QIODevice::Truncate))
                return false;
            return f.write(data) == data.size();
        };

        const QString skillDir = env.home() + "/.agents/skills/stub-demo";
        QVERIFY(QDir().mkpath(skillDir));
        QVERIFY(writeFile(
            skillDir + "/SKILL.md",
            "---\nname: stub-demo\ndescription: Longer frontmatter description for stub savings verification.\n---\n\n# Stub Demo\n\nBody text.\n"));

        Backend backend(regPath, nullptr, false);
        backend.runInitUserPack("stub-pack", "Stub Pack", "Stub mode test pack");
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));

        backend.runImportSkill(skillDir, "stub-pack", "", false, false, false, true);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        backend.runImportSkill(skillDir, "stub-pack", "", false, true, false, true);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));

        // Invalid mode rejected before spawning helper.
        backend.runPlanCleanup("stub-pack", false, "invalid-mode");
        QVERIFY(!backend.auditBusy());
        QVERIFY(backend.auditError().contains("Invalid cleanup mode"));

        // Preview in displace mode, then verify apply in stub mode refuses mismatch.
        backend.runPlanCleanup("stub-pack", false, "displace");
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QCOMPARE(backend.cleanupPlan().value("mode").toString(), QStringLiteral("displace"));
        backend.runApplyCleanup("stub-pack", false, "stub");
        QVERIFY(!backend.auditBusy());
        QVERIFY(backend.auditError().contains("Cleanup preview"));

        // Preview and apply in stub mode.
        backend.runPlanCleanup("stub-pack", false, "stub");
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QCOMPARE(backend.cleanupPlan().value("mode").toString(), QStringLiteral("stub"));
        QCOMPARE(backend.cleanupPlan().value("displaceable").toList().size(), 1);
        backend.runApplyCleanup("stub-pack", false, "stub");
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        const QString manifestPath = backend.lastCleanupManifest();
        QVERIFY(!manifestPath.isEmpty());
        QVERIFY(QFileInfo::exists(skillDir + "/.opinionated-stub.json"));
        QVERIFY(QFileInfo::exists(skillDir + "/SKILL.md"));

        // Edit original backup copy? No, verify diff-observed exposes source_drifts / reappeared_slots keys cleanly.
        backend.runDiffObserved();
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QVERIFY(backend.observedDiff().contains("source_drifts"));
        QVERIFY(backend.observedDiff().contains("reappeared_slots"));

        // Restore removes matching stub directory without force and restores original skill.
        backend.runRestoreCleanup(manifestPath, false);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QVERIFY(!QFileInfo::exists(skillDir + "/.opinionated-stub.json"));
        QVERIFY(QFileInfo::exists(skillDir + "/SKILL.md"));
    }

    void memoryAuditPurgePromoteAndTab() {
        IsolatedEnvGuard env(false);
        const QString regPath = env.xdgData() + "/opinionated/registry.db";
        QVERIFY(QDir().mkpath(env.xdgData() + "/opinionated"));
        auto writeFile = [](const QString &path, const QByteArray &data) {
            QFile f(path);
            if (!f.open(QIODevice::WriteOnly | QIODevice::Truncate))
                return false;
            return f.write(data) == data.size();
        };

        const QString projDir = env.home() + "/demo-proj";
        QVERIFY(QDir().mkpath(projDir));
        const QString encProj = QString(projDir).replace('/', '-');
        const QString memDir = env.home() + "/.claude/projects/" + encProj + "/memory";
        QVERIFY(QDir().mkpath(memDir));
        const QString memFile = memDir + "/note.md";
        QVERIFY(writeFile(memFile, "# Demo Memory\n\nRemember to run tests.\n"));

        Backend backend(regPath, nullptr, false);
        backend.runInitUserPack("mem-pack", "Memory Pack", "Memory promote test pack");
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));

        backend.runMemoryAudit();
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QCOMPARE(backend.memoryReport().value("summary").toMap().value("total_entries").toInt(), 1);
        const QString entryId = backend.memoryReport().value("entries").toList().first().toMap().value("id").toString();
        QVERIFY(!entryId.isEmpty());

        // Apply without preview refuses cleanly.
        backend.runApplyMemoryPurge({memFile});
        QVERIFY(!backend.auditBusy());
        QVERIFY(backend.auditError().contains("purge preview"));

        // Preview + apply + restore.
        backend.runPlanMemoryPurge({memFile});
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        backend.runApplyMemoryPurge({memFile});
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QVERIFY(!QFileInfo::exists(memFile));
        const QString manifestPath = backend.lastMemoryPurgeManifest();
        QVERIFY(!manifestPath.isEmpty());
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);

        backend.runRestoreMemoryPurge(manifestPath, false);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QVERIFY(QFileInfo::exists(memFile));
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);

        // Promote into local.db.
        backend.runPromoteMemory(entryId, "mem-pack", "logbook", false, true);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
        QVERIFY2(backend.auditError().isEmpty(), qPrintable(backend.auditError()));
        QVERIFY(backend.notice().contains("Promoted memory"));

        // Verify QML loads tabMemory with initialTab="memory".
        Theme theme;
        Translator translator;
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("translator", &translator);
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &backend);
        engine.rootContext()->setContextProperty("initialTab", QStringLiteral("memory"));
        engine.load(QUrl("qrc:/Main.qml"));
        QVERIFY(!engine.rootObjects().isEmpty());
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window != nullptr);
        QCOMPARE(window->property("mode").toInt(), 4);
        QVERIFY(item(window->contentItem(), "tabMemory") != nullptr);
        QTRY_VERIFY_WITH_TIMEOUT(!backend.auditBusy(), 15000);
    }

    void upstreamSkillsSourceFilterAndFtsSearch() {
        IsolatedEnvGuard env(false);
        const QString regPath = env.xdgData() + "/opinionated/registry.db";
        const QString upPath = env.path() + "/skills_filter_up.db";
        const QString locPath = env.path() + "/skills_filter_loc/local.db";
        QVERIFY(QDir().mkpath(env.xdgData() + "/opinionated"));
        createSyntheticUpstreamDb(upPath, "skill-filter-pack", "Skill Filter Pack", "s1", "Sym 1");

        // Seed prefixed and unprefixed skills + skill_sections_fts entries.
        {
            const QString cname = QStringLiteral("seed_skill_filter");
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(upPath);
                QVERIFY(db.open());
                QSqlQuery q(db);
                auto execOk = [&](const QString &sql) {
                    QVERIFY(q.exec(sql));
                };
                execOk("INSERT INTO skills VALUES ('agents--alpha', 'Alpha metadata', '[\"SKILL.md\",\"ref.md\"]')");
                execOk("INSERT INTO skills VALUES ('claude-plugin--beta', 'Beta tool with needleterm', '[\"SKILL.md\"]')");
                execOk("INSERT INTO skills VALUES ('grok-bundled--gamma', 'Gamma workflow', '[\"SKILL.md\"]')");
                execOk("INSERT INTO skills VALUES ('plain-skill', 'Unprefixed skill', '[\"SKILL.md\"]')");
                execOk("INSERT INTO skill_docs(skill_name, filename, title, body) VALUES ('agents--alpha', 'SKILL.md', 'Alpha', 'alpha body')");
                execOk("INSERT INTO skill_docs(skill_name, filename, title, body) VALUES ('agents--alpha', 'ref.md', 'Alpha Ref', 'contains unique needleterm inside body')");
                execOk("INSERT INTO skill_docs(skill_name, filename, title, body) VALUES ('claude-plugin--beta', 'SKILL.md', 'Beta', 'beta body')");
                execOk("INSERT INTO skill_docs(skill_name, filename, title, body) VALUES ('grok-bundled--gamma', 'SKILL.md', 'Gamma', 'gamma body')");
                execOk("INSERT INTO skill_docs(skill_name, filename, title, body) VALUES ('plain-skill', 'SKILL.md', 'Plain', 'plain body')");
                execOk("INSERT INTO skill_sections(section_id, skill_name, filename, heading, level, seq, body) VALUES ('sec-a-ref', 'agents--alpha', 'ref.md', 'Alpha Ref', 1, 1, 'contains unique needleterm inside body')");
                execOk("INSERT INTO skill_sections_fts(heading, skill_name, filename, body, section_id) VALUES ('Alpha Ref', 'agents--alpha', 'ref.md', 'contains unique needleterm inside body', 'sec-a-ref')");
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
        }

        Backend backend(regPath, nullptr, false);
        QVERIFY(backend.addPack("skill-filter-pack", "Skill Filter Pack", "", upPath, locPath, "", "", ""));
        QVERIFY(backend.selectPack("skill-filter-pack"));
        // Full packs default to the Skills section without manually switching.
        QCOMPARE(backend.upstreamSection(), QStringLiteral("skills"));

        // Total includes pre-seeded 'omarchy' doc + 5 added docs = 6.
        const int totalAll = backend.upstreamTotalCount();
        QCOMPARE(totalAll, 6);
        QCOMPARE(backend.upstreamItems().size(), totalAll);

        // Sources list includes All + agents + claude-plugin + grok-bundled + Other.
        QStringList srcKeys;
        for (const QVariant &v : backend.upstreamSkillSources())
            srcKeys << v.toMap().value("key").toString();
        QCOMPARE(srcKeys, (QStringList{"", "agents", "claude-plugin", "grok-bundled", "__none__"}));

        // Filter by source prefix; totalCount stays unfiltered.
        backend.setUpstreamSkillSource("agents");
        QCOMPARE(backend.upstreamItems().size(), 2);
        QCOMPARE(backend.upstreamTotalCount(), totalAll);
        QCOMPARE(backend.upstreamItems().first().toMap().value("source").toString(), QStringLiteral("agents"));

        // Filter SKILL.md only within agents.
        backend.setUpstreamSkillDocFilter("skill_md");
        QCOMPARE(backend.upstreamItems().size(), 1);
        QCOMPARE(backend.upstreamItems().first().toMap().value("id").toString(), QStringLiteral("skill:agents--alpha/SKILL.md"));

        // Filter Other (unprefixed skills).
        backend.setUpstreamSkillDocFilter("");
        backend.setUpstreamSkillSource("__none__");
        for (const QVariant &v : backend.upstreamItems())
            QVERIFY(!v.toMap().value("id").toString().contains("--"));

        // Create a local override linked to skill:grok-bundled--gamma and verify 'linked' doc filter.
        backend.setUpstreamSkillSource("");
        const QString saved = backend.saveLocalEntry(
            "ov-gamma", "override", "Override Gamma", "", "body", "override", "",
            "skill:grok-bundled--gamma", "override", true, false, "skill");
        QVERIFY(!saved.isEmpty());
        backend.setUpstreamSkillDocFilter("linked");
        QCOMPARE(backend.upstreamItems().size(), 1);
        QCOMPARE(backend.upstreamItems().first().toMap().value("id").toString(), QStringLiteral("skill:grok-bundled--gamma/SKILL.md"));

        // FTS5 body search ranks metadata match ahead of body-only match and combines with source filter.
        backend.setUpstreamSkillDocFilter("");
        backend.setUpstreamSearch("needleterm");
        QCOMPARE(backend.upstreamItems().size(), 2);
        QCOMPARE(backend.upstreamItems().at(0).toMap().value("id").toString(), QStringLiteral("skill:claude-plugin--beta/SKILL.md"));
        QCOMPARE(backend.upstreamItems().at(1).toMap().value("id").toString(), QStringLiteral("skill:agents--alpha/ref.md"));
        backend.setUpstreamSkillSource("agents");
        QCOMPARE(backend.upstreamItems().size(), 1);
        QCOMPARE(backend.upstreamItems().at(0).toMap().value("id").toString(), QStringLiteral("skill:agents--alpha/ref.md"));

        // Direct openUpstreamBySlug clears active source/doc filters so target is visible.
        backend.setUpstreamSkillDocFilter("skill_md");
        QVERIFY(backend.openUpstreamBySlug("skill:grok-bundled--gamma/SKILL.md"));
        QVERIFY(backend.upstreamSkillSource().isEmpty());
        QVERIFY(backend.upstreamSkillDocFilter().isEmpty());

        // Verify QML instantiates both new combo boxes cleanly.
        Theme theme;
        Translator translator;
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("translator", &translator);
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &backend);
        engine.rootContext()->setContextProperty("initialTab", QStringLiteral("upstream"));
        engine.load(QUrl("qrc:/Main.qml"));
        QVERIFY(!engine.rootObjects().isEmpty());
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window != nullptr);
        QVERIFY(item(window->contentItem(), "upstreamSkillSourceCombo") != nullptr);
        QVERIFY(item(window->contentItem(), "upstreamSkillDocFilterCombo") != nullptr);

        // Verify Upstream section button order (Skills, Assets, Corpora), labels, and default selection.
        auto *skillsBtn = item(window->contentItem(), "upstreamSectionSkillsBtn");
        auto *assetsBtn = item(window->contentItem(), "upstreamSectionAssetsBtn");
        auto *corporaBtn = item(window->contentItem(), "upstreamSectionCorporaBtn");
        QVERIFY(skillsBtn != nullptr);
        QVERIFY(assetsBtn != nullptr);
        QVERIFY(corporaBtn != nullptr);
        QCOMPARE(skillsBtn->property("text").toString(), QStringLiteral("Skills"));
        QCOMPARE(assetsBtn->property("text").toString(), QStringLiteral("Assets"));
        QCOMPARE(corporaBtn->property("text").toString(), QStringLiteral("Corpora"));
        QVERIFY(skillsBtn->property("accentFill").toBool());
        QVERIFY(!assetsBtn->property("accentFill").toBool());
        QVERIFY(!corporaBtn->property("accentFill").toBool());
        QVERIFY(skillsBtn->x() < assetsBtn->x());
        QVERIFY(assetsBtn->x() < corporaBtn->x());

        // Verify a pack without skills and with a populated assets table defaults to 'assets'.
        const QString assetsUp = env.path() + "/assets_default_up.db";
        const QString assetsLoc = env.path() + "/assets_default_loc/local.db";
        createSyntheticUpstreamDb(assetsUp, "assets-only", "Assets Default", "prob-a", "Problem A");
        {
            const QString cname = QStringLiteral("seed_assets_default");
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(assetsUp);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("DROP TABLE skill_sections_fts"));
                QVERIFY(q.exec("DROP TABLE skill_sections"));
                QVERIFY(q.exec("DROP TABLE skill_docs"));
                QVERIFY(q.exec("DROP TABLE skills"));
                QVERIFY(q.exec("UPDATE meta SET value = '0' WHERE key IN ('skill_count','doc_count')"));
                QVERIFY(q.exec("INSERT INTO assets VALUES ('demo.sh', 'demo', 'demo.sh', 493, '092c79e8f80e559e404bcf660c48f3522b67aba9ff1484b0367e1a4ddef7431d', 4, X'6563686f')"));
                QVERIFY(q.exec("UPDATE meta SET value = '1' WHERE key = 'asset_count'"));
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
        }
        QVERIFY(backend.addPack("assets-only", "Assets Default", "", assetsUp, assetsLoc, "", "", ""));
        QVERIFY(backend.selectPack("assets-only"));
        QCOMPARE(backend.upstreamSection(), QStringLiteral("assets"));
    }

    void smoothWheelScrollAndMomentum() {
        IsolatedEnvGuard env(false);
        const QString regPath = env.path() + "/scroll_reg.db";
        const QString upPath = env.path() + "/scroll_up.db";
        const QString locPath = env.path() + "/scroll_loc/local.db";
        createSyntheticUpstreamDb(upPath, "scroll-pack", "Scroll Pack", "prob-scroll", "Scroll Problem");
        {
            const QString cname = QStringLiteral("seed_scroll_pack");
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(upPath);
                QVERIFY(db.open());
                QSqlQuery q(db);
                for (int i = 1; i <= 30; ++i) {
                    const QString slug = QStringLiteral("skill-%1").arg(i, 2, 10, QLatin1Char('0'));
                    q.prepare("INSERT INTO skills VALUES (?, ?, '[\"SKILL.md\"]')");
                    q.addBindValue(slug);
                    q.addBindValue(QStringLiteral("Scroll test skill %1").arg(i));
                    QVERIFY(q.exec());
                    q.prepare("INSERT INTO skill_docs(skill_name, filename, title, body) VALUES (?, 'SKILL.md', ?, 'body')");
                    q.addBindValue(slug);
                    q.addBindValue(QStringLiteral("Skill %1").arg(i));
                    QVERIFY(q.exec());
                }
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
        }

        Theme theme(env.path());
        Translator translator(env.path() + "/language");
        Backend backend(regPath, nullptr, false);
        QVERIFY(backend.addPack("scroll-pack", "Scroll Pack", "", upPath, locPath, "", "", ""));
        QVERIFY(backend.selectPack("scroll-pack"));

        QQmlApplicationEngine engine;
        QStringList warnings;
        connect(&engine, &QQmlEngine::warnings, this, [&](const QList<QQmlError> &errors) {
            for (const auto &error : errors)
                warnings << error.toString();
        });
        engine.rootContext()->setContextProperty("translator", &translator);
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &backend);
        engine.rootContext()->setContextProperty("initialTab", QStringLiteral("upstream"));
        engine.load(QUrl("qrc:/Main.qml"));
        QVERIFY(!engine.rootObjects().isEmpty());
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window != nullptr);
        QVERIFY(QTest::qWaitForWindowExposed(window));

        auto *list = item(window->contentItem(), "upstreamList");
        QVERIFY(list != nullptr);
        QTRY_VERIFY(list->property("contentHeight").toReal() > list->property("height").toReal());

        const QPointF scenePos = list->mapToScene(QPointF(list->width() * 0.5, list->height() * 0.5));
        const QPointF globalPos = window->mapToGlobal(scenePos);
        auto sendWheel = [&](QPoint pixelDelta, QPoint angleDelta) {
            QWheelEvent ev(scenePos, globalPos, pixelDelta, angleDelta,
                           Qt::NoButton, Qt::NoModifier, Qt::NoScrollPhase, false);
            QCoreApplication::sendEvent(window, &ev);
        };

        // Mouse wheel downward triggers boosted scrolling and continues via kinetic momentum.
        list->setProperty("contentY", 0.0);
        sendWheel(QPoint(0, 0), QPoint(0, -120));
        QTRY_VERIFY(list->property("contentY").toReal() > 10.0);
        const qreal earlyY = list->property("contentY").toReal();
        QTest::qWait(250);
        const qreal finalY = list->property("contentY").toReal();
        QVERIFY2(finalY > earlyY, qPrintable(QStringLiteral("expected momentum: early=%1 final=%2").arg(earlyY).arg(finalY)));
        QVERIFY2(finalY >= 90.0, qPrintable(QStringLiteral("expected boosted wheel distance: final=%1").arg(finalY)));

        // Mouse wheel upward scrolls back toward the top.
        sendWheel(QPoint(0, 0), QPoint(0, 120));
        QTRY_VERIFY(list->property("contentY").toReal() < finalY - 40.0);

        // Touchpad pixelDelta applies touchpadScale boost and coasts after finger lift.
        QMetaObject::invokeMethod(list, "cancelFlick");
        list->setProperty("contentY", 0.0);
        for (int i = 0; i < 3; ++i) {
            sendWheel(QPoint(0, -12), QPoint(0, -12));
            QTest::qWait(16);
        }
        const qreal afterBurstY = list->property("contentY").toReal();
        QVERIFY2(afterBurstY >= 80.0, qPrintable(QStringLiteral("expected touchpadScale boost: afterBurst=%1").arg(afterBurstY)));
        QTest::qWait(250);
        const qreal afterCoastY = list->property("contentY").toReal();
        QVERIFY2(afterCoastY > afterBurstY + 20.0, qPrintable(QStringLiteral("expected touchpad coasting: burst=%1 coast=%2").arg(afterBurstY).arg(afterCoastY)));

        QVERIFY2(warnings.isEmpty(), qPrintable(warnings.join('\n')));
    }

    void upstreamSkillTierFilterAndBadges() {
        IsolatedEnvGuard env(false);
        const QString regPath = env.path() + "/tier_reg.db";
        const QString packDir = env.path() + "/observed_pack";
        QVERIFY(QDir().mkpath(packDir));
        const QString upPath = packDir + "/upstream.db";
        const QString locPath = packDir + "/local/local.db";
        createSyntheticUpstreamDb(upPath, "obs-tier-pack", "Observed Tier Pack", "prob-t", "Tier Problem");
        {
            const QString cname = QStringLiteral("seed_tier_pack");
            {
                QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", cname);
                db.setDatabaseName(upPath);
                QVERIFY(db.open());
                QSqlQuery q(db);
                QVERIFY(q.exec("INSERT INTO skills VALUES ('user--one', 'User standalone skill', '[\"SKILL.md\",\"notes.md\"]')"));
                QVERIFY(q.exec("INSERT INTO skills VALUES ('os--two', 'OS stock skill', '[\"SKILL.md\"]')"));
                QVERIFY(q.exec("INSERT INTO skills VALUES ('plug--three', 'Plugin skill', '[\"SKILL.md\"]')"));
                QVERIFY(q.exec("INSERT INTO skills VALUES ('vend--four', 'Vendor skill', '[\"SKILL.md\"]')"));
                QVERIFY(q.exec("INSERT INTO skill_docs(skill_name, filename, title, body) VALUES ('user--one', 'SKILL.md', 'User One', 'u1')"));
                QVERIFY(q.exec("INSERT INTO skill_docs(skill_name, filename, title, body) VALUES ('user--one', 'notes.md', 'User Notes', 'u2')"));
                QVERIFY(q.exec("INSERT INTO skill_docs(skill_name, filename, title, body) VALUES ('os--two', 'SKILL.md', 'OS Two', 'o1')"));
                QVERIFY(q.exec("INSERT INTO skill_docs(skill_name, filename, title, body) VALUES ('plug--three', 'SKILL.md', 'Plug Three', 'p1')"));
                QVERIFY(q.exec("INSERT INTO skill_docs(skill_name, filename, title, body) VALUES ('vend--four', 'SKILL.md', 'Vend Four', 'v1')"));
                db.close();
            }
            QSqlDatabase::removeDatabase(cname);
        }

        // Write snapshot-manifest.json matching obs-tier-pack, leaving pre-seeded 'omarchy' untiered.
        const QByteArray manifest = R"JSON({
          "schema_version": 1,
          "pack_id": "obs-tier-pack",
          "skills": [
            {"slug": "user--one", "tier": "user-actionable"},
            {"slug": "os--two", "tier": "os-stock"},
            {"slug": "plug--three", "tier": "plugin-managed"},
            {"slug": "vend--four", "tier": "vendor-builtin"}
          ]
        })JSON";
        QVERIFY(write(packDir + "/snapshot-manifest.json", manifest));

        // Add a second pack without snapshot-manifest.json to verify tiers stay empty there.
        const QString plainDir = env.path() + "/plain_pack";
        QVERIFY(QDir().mkpath(plainDir));
        const QString plainUp = plainDir + "/upstream.db";
        const QString plainLoc = plainDir + "/local/local.db";
        createSyntheticUpstreamDb(plainUp, "plain-tier-pack", "Plain Pack", "prob-p", "Plain Problem");

        Backend backend(regPath, nullptr, false);
        QVERIFY(backend.addPack("plain-tier-pack", "Plain Pack", "", plainUp, plainLoc, "", "", ""));
        QVERIFY(backend.selectPack("plain-tier-pack"));
        QVERIFY(backend.upstreamSkillTiers().isEmpty());

        QVERIFY(backend.addPack("obs-tier-pack", "Observed Tier Pack", "", upPath, locPath, "", "", ""));
        QVERIFY(backend.selectPack("obs-tier-pack"));
        QCOMPARE(backend.upstreamSection(), QStringLiteral("skills"));

        QStringList tierKeys;
        for (const QVariant &v : backend.upstreamSkillTiers())
            tierKeys << v.toMap().value("key").toString();
        QCOMPARE(tierKeys, (QStringList{"", "user-actionable", "os-stock", "plugin-managed", "vendor-builtin", "__none__"}));

        const int totalDocs = backend.upstreamTotalCount();
        QCOMPARE(totalDocs, 6);

        // Filter to user-actionable; total stays unfiltered, tier field populated on items.
        backend.setUpstreamSkillTier("user-actionable");
        QCOMPARE(backend.upstreamItems().size(), 2);
        QCOMPARE(backend.upstreamTotalCount(), totalDocs);
        QCOMPARE(backend.upstreamItems().first().toMap().value("tier").toString(), QStringLiteral("user-actionable"));

        // Combine tier + docFilter.
        backend.setUpstreamSkillDocFilter("skill_md");
        QCOMPARE(backend.upstreamItems().size(), 1);
        QCOMPARE(backend.upstreamItems().first().toMap().value("id").toString(), QStringLiteral("skill:user--one/SKILL.md"));

        // Untiered filter matches pre-seeded 'omarchy'.
        backend.setUpstreamSkillDocFilter("");
        backend.setUpstreamSkillTier("__none__");
        QCOMPARE(backend.upstreamItems().size(), 1);
        QCOMPARE(backend.upstreamItems().first().toMap().value("id").toString(), QStringLiteral("skill:omarchy/SKILL.md"));

        // Direct openUpstreamBySlug clears active tier filter and populates selectedUpstream.tier.
        QVERIFY(backend.openUpstreamBySlug("skill:vend--four/SKILL.md"));
        QVERIFY(backend.upstreamSkillTier().isEmpty());
        QCOMPARE(backend.selectedUpstream().value("tier").toString(), QStringLiteral("vendor-builtin"));

        // Verify QML shows tier filter combo and detail tier badge.
        Theme theme(env.path());
        Translator translator(env.path() + "/language");
        QQmlApplicationEngine engine;
        QStringList warnings;
        connect(&engine, &QQmlEngine::warnings, this, [&](const QList<QQmlError> &errors) {
            for (const auto &error : errors)
                warnings << error.toString();
        });
        engine.rootContext()->setContextProperty("translator", &translator);
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &backend);
        engine.rootContext()->setContextProperty("initialTab", QStringLiteral("upstream"));
        engine.load(QUrl("qrc:/Main.qml"));
        QVERIFY(!engine.rootObjects().isEmpty());
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window != nullptr);
        auto *combo = item(window->contentItem(), "upstreamSkillTierCombo");
        auto *badge = item(window->contentItem(), "upstreamDetailTierBadge");
        QVERIFY(combo != nullptr);
        QVERIFY(combo->isVisible());
        QVERIFY(badge != nullptr);
        QVERIFY(badge->isVisible());
        QVERIFY2(warnings.isEmpty(), qPrintable(warnings.join('\n')));
    }
};

QTEST_MAIN(OpinionatedTests)
#include "opinionated_tests.moc"
