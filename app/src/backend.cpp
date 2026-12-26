#include "backend.h"
#include "markdown.h"

#include <QClipboard>
#include <QCoreApplication>
#include <QCryptographicHash>
#include <QDateTime>
#include <QDeadlineTimer>
#include <QDir>
#include <QFile>
#include <QFileInfo>
#include <QGuiApplication>
#include <QHostAddress>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QRegularExpression>
#include <QScopeGuard>
#include <QSet>
#include <QSqlDatabase>
#include <QSqlError>
#include <QSqlQuery>
#include <QStandardPaths>
#include <QThread>
#include <QUrl>
#include <atomic>
#include <cerrno>
#include <cstdlib>
#include <cstring>
#include <dirent.h>
#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

namespace {

std::atomic<int> g_connSeq{1};
constexpr int kMaxProcStdoutBytes = 1048576;       // 1 MiB cap for maintenance stdout
constexpr int kMaxAuditStdoutBytes = 4 * 1048576;  // 4 MiB cap for audit/diff JSON stdout
constexpr int kMaxAuditStderrBytes = 256 * 1024;   // 256 KiB cap for audit stderr
constexpr int kProcTimeoutMs = 60000;

QString defaultDataRoot() {
    const QString xdg = qEnvironmentVariable("XDG_DATA_HOME").trimmed();
    const QString base = xdg.isEmpty() ? (QDir::homePath() + QStringLiteral("/.local/share")) : xdg;
    return QDir::cleanPath(base + QStringLiteral("/opinionated"));
}

void stripPythonOverrideEnv(QProcessEnvironment &env) {
    for (const char *k : {
             "PYTHONPATH",
             "PYTHONHOME",
             "PYTHONSTARTUP",
             "PYTHONINSPECT",
             "PYTHONUSERBASE",
             "PYTHONEXECUTABLE",
             "PYTHONOPTIMIZE",
         }) {
        env.remove(QString::fromLatin1(k));
    }
}

bool containsNulByte(const QString &s) {
    return s.contains(QChar('\0'));
}

const char kLocalFtsSql[] =
    "CREATE VIRTUAL TABLE IF NOT EXISTS local_fts USING fts5(\n"
    "    title,\n"
    "    summary,\n"
    "    supersedes,\n"
    "    tags,\n"
    "    body,\n"
    "    entry_id UNINDEXED,\n"
    "    tokenize = \"unicode61 remove_diacritics 2\"\n"
    ")";

const char kLocalFtsCanonicalSql[] =
    "CREATE VIRTUAL TABLE local_fts USING fts5(\n"
    "    title,\n"
    "    summary,\n"
    "    supersedes,\n"
    "    tags,\n"
    "    body,\n"
    "    entry_id UNINDEXED,\n"
    "    tokenize = \"unicode61 remove_diacritics 2\"\n"
    ")";

QString defaultRegistryPath() {
    if (const QString env = qEnvironmentVariable("OPINIONATED_REGISTRY_DB"); !env.isEmpty())
        return env;
    const QString xdg = qEnvironmentVariable("XDG_DATA_HOME");
    const QString base = xdg.isEmpty() ? (QDir::homePath() + "/.local/share") : xdg;
    return base + "/opinionated/registry.db";
}

bool isValidPackId(const QString &s) {
    static const QRegularExpression re(QStringLiteral("\\A[a-z0-9][a-z0-9-]{0,127}\\z"));
    return !s.isEmpty() && s.size() <= 128 && re.match(s).hasMatch();
}

bool isValidSlug(const QString &s) {
    static const QRegularExpression re(QStringLiteral("\\A[a-z0-9][a-z0-9-]*\\z"));
    return !s.isEmpty() && re.match(s).hasMatch();
}

bool isValidRepoSlug(const QString &s) {
    static const QRegularExpression re(QStringLiteral("\\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\\z"));
    return !s.isEmpty() && re.match(s).hasMatch();
}

bool isValidGitCommit(const QString &s) {
    static const QRegularExpression re(QStringLiteral("\\A[0-9a-f]{40}\\z"));
    return !s.isEmpty() && re.match(s).hasMatch();
}

bool isValidUtf8Bytes(const QByteArray &bytes);

bool isValidExplicitLocalId(const QString &s) {
    if (s.isEmpty() || s.size() > 200 || s != s.trimmed())
        return false;
    for (const QChar c : s) {
        if (c.unicode() < 0x20 || c.unicode() == 0x7f || c.isSpace() || c == '/' || c == '\\')
            return false;
    }
    return true;
}

bool isValidEnvPrefix(const QString &s) {
    static const QRegularExpression re(QStringLiteral("\\A[A-Z_][A-Z0-9_]*\\z"));
    return !s.isEmpty() && re.match(s).hasMatch();
}

QString deriveEnvPrefix(const QString &name) {
    static const QRegularExpression nonAlnum(QStringLiteral("[^A-Z0-9]+"));
    QString prefix = name.toUpper().replace(nonAlnum, QStringLiteral("_"));
    while (prefix.startsWith('_'))
        prefix.remove(0, 1);
    while (prefix.endsWith('_'))
        prefix.chop(1);
    if (prefix.isEmpty())
        return {};
    if (prefix.at(0).isDigit())
        prefix.prepend('_');
    return isValidEnvPrefix(prefix) ? prefix : QString();
}

QString normalizeSql(const QString &sqlText) {
    QString s = sqlText.trimmed();
    while (s.endsWith(';'))
        s.chop(1);
    s = s.trimmed();

    QString collapsed;
    collapsed.reserve(s.size());
    bool inQuote = false;
    QChar quoteChar;
    bool prevSpace = false;
    for (int i = 0; i < s.size(); ++i) {
        const QChar c = s.at(i);
        if (inQuote) {
            collapsed.append(c);
            if (c == quoteChar) {
                if (i + 1 < s.size() && s.at(i + 1) == quoteChar) {
                    collapsed.append(s.at(i + 1));
                    ++i;
                } else {
                    inQuote = false;
                }
            }
            prevSpace = false;
        } else if (c == '\'' || c == '"') {
            inQuote = true;
            quoteChar = c;
            collapsed.append(c);
            prevSpace = false;
        } else if (c.isSpace()) {
            if (!prevSpace && !collapsed.isEmpty()) {
                collapsed.append(' ');
                prevSpace = true;
            }
        } else {
            collapsed.append(c.toLower());
            prevSpace = false;
        }
    }
    if (collapsed.endsWith(' '))
        collapsed.chop(1);

    static const QRegularExpression ifNotExistsRe(QStringLiteral("\\bcreate\\s+(table|index)\\s+if\\s+not\\s+exists\\b"));
    collapsed.replace(ifNotExistsRe, QStringLiteral("create \\1"));
    static const QRegularExpression vIfNotExistsRe(QStringLiteral("\\bcreate\\s+virtual\\s+table\\s+if\\s+not\\s+exists\\b"));
    collapsed.replace(vIfNotExistsRe, QStringLiteral("create virtual table"));

    // Strip spaces around ( ) , = outside quotes.
    QString out;
    out.reserve(collapsed.size());
    inQuote = false;
    quoteChar = QChar();
    for (int i = 0; i < collapsed.size(); ++i) {
        const QChar c = collapsed.at(i);
        if (inQuote) {
            out.append(c);
            if (c == quoteChar) {
                if (i + 1 < collapsed.size() && collapsed.at(i + 1) == quoteChar) {
                    out.append(collapsed.at(i + 1));
                    ++i;
                } else {
                    inQuote = false;
                }
            }
            continue;
        }
        if (c == '\'' || c == '"') {
            inQuote = true;
            quoteChar = c;
            out.append(c);
            continue;
        }
        if (c == ' ') {
            const QChar prev = out.isEmpty() ? QChar() : out.at(out.size() - 1);
            const QChar next = (i + 1 < collapsed.size()) ? collapsed.at(i + 1) : QChar();
            if (prev == '(' || prev == ')' || prev == ',' || prev == '='
                || next == '(' || next == ')' || next == ',' || next == '=') {
                continue;
            }
        }
        out.append(c);
    }
    static const QRegularExpression tokSqRe(QStringLiteral("tokenize='([^']*)'"));
    out.replace(tokSqRe, QStringLiteral("tokenize=\"\\1\""));
    return out;
}

QString normalizeIndexSql(const QString &raw) {
    QString out = normalizeSql(raw);
    static const QRegularExpression qIdentRe(QStringLiteral("\"([A-Za-z_][A-Za-z0-9_]*)\""));
    out.replace(qIdentRe, QStringLiteral("\\1"));
    return out;
}

bool splitSqlClauses(const QString &innerSql, QStringList *outClauses) {
    outClauses->clear();
    QString cur;
    int depth = 0;
    QChar quote;
    for (int i = 0; i < innerSql.size(); ++i) {
        const QChar ch = innerSql.at(i);
        if (!quote.isNull()) {
            cur.append(ch);
            if (ch == quote) {
                if (i + 1 < innerSql.size() && innerSql.at(i + 1) == quote) {
                    cur.append(innerSql.at(i + 1));
                    ++i;
                } else {
                    quote = QChar();
                }
            }
        } else if (ch == '\'' || ch == '"') {
            quote = ch;
            cur.append(ch);
        } else if (ch == '(') {
            ++depth;
            cur.append(ch);
        } else if (ch == ')') {
            --depth;
            if (depth < 0)
                return false;
            cur.append(ch);
        } else if (ch == ',' && depth == 0) {
            const QString part = cur.trimmed();
            if (part.isEmpty())
                return false;
            *outClauses << part;
            cur.clear();
        } else {
            cur.append(ch);
        }
    }
    if (depth != 0 || !quote.isNull())
        return false;
    const QString tail = cur.trimmed();
    if (tail.isEmpty())
        return false;
    *outClauses << tail;
    return true;
}

bool validateLocalEntriesDdl(const QString &entSql, const QSet<QString> &colNames, const QStringList &pkCols,
                             bool *hasCurrentKind, bool *hasRelCheck, QString *errOut) {
    *hasCurrentKind = false;
    *hasRelCheck = false;
    static const QSet<QString> baseCols = {
        QStringLiteral("id"), QStringLiteral("kind"), QStringLiteral("title"),
        QStringLiteral("summary"), QStringLiteral("body"), QStringLiteral("tags"),
        QStringLiteral("supersedes"), QStringLiteral("created_at"),
        QStringLiteral("updated_at"), QStringLiteral("active"),
    };
    static const QSet<QString> reqCols = {
        QStringLiteral("id"), QStringLiteral("kind"), QStringLiteral("title"),
        QStringLiteral("summary"), QStringLiteral("body"), QStringLiteral("tags"),
        QStringLiteral("supersedes"), QStringLiteral("source_slug"), QStringLiteral("relation"),
        QStringLiteral("created_at"), QStringLiteral("updated_at"), QStringLiteral("active"),
    };
    if (pkCols != QStringList{QStringLiteral("id")}) {
        if (errOut)
            *errOut = QStringLiteral("Refusing local_entries with unexpected primary key");
        return false;
    }
    for (const QString &c : colNames) {
        if (!reqCols.contains(c)) {
            if (errOut)
                *errOut = QStringLiteral("Refusing local_entries with unexpected column '%1'").arg(c);
            return false;
        }
    }
    if (!colNames.contains(baseCols)) {
        if (errOut)
            *errOut = QStringLiteral("Refusing local_entries missing required base columns");
        return false;
    }

    const QString normEnt = normalizeSql(entSql);
    int prefixLen = -1;
    for (const QString &pfx : {QStringLiteral("create table \"local_entries\"("), QStringLiteral("create table local_entries(")}) {
        if (normEnt.startsWith(pfx)) {
            prefixLen = pfx.size();
            break;
        }
    }
    if (prefixLen < 0 || !normEnt.endsWith(')'))
        return false;

    QStringList clauses;
    if (!splitSqlClauses(normEnt.mid(prefixLen, normEnt.size() - prefixLen - 1), &clauses) || clauses.isEmpty())
        return false;

    static const QString currentKindCheck = QStringLiteral("check(kind in('override','device','env','logbook'))");
    static const QString legacyKindCheck = QStringLiteral("check(kind in('override','device','logbook'))");
    static const QString relationCheck = QStringLiteral("check(relation in('','override','clone','note'))");

    static const QHash<QString, QSet<QString>> allowedColDefs = {
        {QStringLiteral("id"), {QStringLiteral("id text primary key"), QStringLiteral("id text not null primary key"), QStringLiteral("id text")}},
        {QStringLiteral("kind"), {
            QStringLiteral("kind text not null ") + currentKindCheck,
            QStringLiteral("kind text not null ") + legacyKindCheck,
        }},
        {QStringLiteral("title"), {QStringLiteral("title text not null")}},
        {QStringLiteral("summary"), {QStringLiteral("summary text")}},
        {QStringLiteral("body"), {QStringLiteral("body text not null")}},
        {QStringLiteral("tags"), {QStringLiteral("tags text")}},
        {QStringLiteral("supersedes"), {QStringLiteral("supersedes text")}},
        {QStringLiteral("source_slug"), {QStringLiteral("source_slug text not null default ''")}},
        {QStringLiteral("relation"), {
            QStringLiteral("relation text not null default '' ") + relationCheck,
            QStringLiteral("relation text not null default ''"),
        }},
        {QStringLiteral("created_at"), {QStringLiteral("created_at text not null")}},
        {QStringLiteral("updated_at"), {QStringLiteral("updated_at text not null")}},
        {QStringLiteral("active"), {QStringLiteral("active integer not null default 1"), QStringLiteral("active integer default 1")}},
    };

    QSet<QString> seenCols;
    bool hasPkClause = false;
    for (const QString &clause : clauses) {
        if (clause == QStringLiteral("primary key(id)")) {
            if (hasPkClause)
                return false;
            hasPkClause = true;
            continue;
        }
        const int sp = clause.indexOf(' ');
        if (sp <= 0)
            return false;
        const QString colName = clause.left(sp);
        if (!allowedColDefs.contains(colName) || seenCols.contains(colName))
            return false;
        if (!allowedColDefs.value(colName).contains(clause))
            return false;
        seenCols.insert(colName);
        if (colName == QStringLiteral("kind"))
            *hasCurrentKind = (clause == QStringLiteral("kind text not null ") + currentKindCheck);
        else if (colName == QStringLiteral("relation"))
            *hasRelCheck = (clause == QStringLiteral("relation text not null default '' ") + relationCheck);
    }
    if (!seenCols.contains(colNames) || seenCols != colNames) {
        if (errOut)
            *errOut = QStringLiteral("Refusing local_entries with unrecognized schema or constraints");
        return false;
    }
    return true;
}

QString absoluteNormalizedPath(const QString &path) {
    if (path.isEmpty())
        return {};
    return QDir::cleanPath(QFileInfo(path).absoluteFilePath());
}

QString canonicalPathForCompare(const QString &path) {
    if (path.isEmpty())
        return {};
    const QString cleanAbs = QDir::cleanPath(QFileInfo(path).absoluteFilePath());
    if (cleanAbs.isEmpty() || !cleanAbs.startsWith('/'))
        return cleanAbs;
    QStringList pending = cleanAbs.mid(1).split('/', Qt::SkipEmptyParts);
    QStringList resolved;
    int symlinkFollows = 0;
    while (!pending.isEmpty()) {
        const QString comp = pending.takeFirst();
        if (comp == QLatin1String("."))
            continue;
        if (comp == QLatin1String("..")) {
            if (!resolved.isEmpty())
                resolved.removeLast();
            continue;
        }
        const QString candidate = QStringLiteral("/") + (resolved + QStringList{comp}).join('/');
        const QByteArray candBa = QFile::encodeName(candidate);
        struct stat st {};
        if (::lstat(candBa.constData(), &st) == 0 && S_ISLNK(st.st_mode)) {
            if (++symlinkFollows > 40)
                return cleanAbs;
            QByteArray linkBuf(4096, '\0');
            const ssize_t rlen = ::readlink(candBa.constData(), linkBuf.data(), static_cast<size_t>(linkBuf.size()));
            if (rlen > 0 && rlen < linkBuf.size()) {
                const QString target = QFile::decodeName(linkBuf.left(static_cast<int>(rlen)));
                QStringList targetParts;
                if (target.startsWith('/')) {
                    resolved.clear();
                    targetParts = target.mid(1).split('/', Qt::SkipEmptyParts);
                } else {
                    targetParts = target.split('/', Qt::SkipEmptyParts);
                }
                while (!targetParts.isEmpty())
                    pending.prepend(targetParts.takeLast());
                continue;
            }
        }
        resolved.append(comp);
    }
    return QStringLiteral("/") + resolved.join('/');
}

bool sameFileOrPath(const QString &a, const QString &b) {
    if (a.isEmpty() || b.isEmpty())
        return false;
    if (absoluteNormalizedPath(a) == absoluteNormalizedPath(b))
        return true;
    if (canonicalPathForCompare(a) == canonicalPathForCompare(b))
        return true;

    struct stat stA {};
    struct stat stB {};
    const QByteArray baA = a.toLocal8Bit();
    const QByteArray baB = b.toLocal8Bit();
    if (::stat(baA.constData(), &stA) == 0 && ::stat(baB.constData(), &stB) == 0) {
        if (stA.st_dev == stB.st_dev && stA.st_ino == stB.st_ino)
            return true;
    }
    if (::lstat(baA.constData(), &stA) == 0 && ::lstat(baB.constData(), &stB) == 0) {
        if (stA.st_dev == stB.st_dev && stA.st_ino == stB.st_ino)
            return true;
    }
    return false;
}

enum class DbFamilyRole {
    Generic,
    Upstream,
    Local,
    Registry,
};

QStringList expandDbFamily(const QString &p, DbFamilyRole role = DbFamilyRole::Generic) {
    if (p.isEmpty())
        return {};
    const QString rawAbs = absoluteNormalizedPath(p);
    const QString canon = canonicalPathForCompare(rawAbs);
    QStringList bases;
    if (!rawAbs.isEmpty())
        bases << rawAbs;
    if (!canon.isEmpty() && !bases.contains(canon))
        bases << canon;

    QStringList out;
    auto addUnique = [&out](const QString &item) {
        if (!item.isEmpty() && !out.contains(item))
            out << item;
    };
    for (const QString &base : bases) {
        addUnique(base);
        addUnique(base + QStringLiteral("-wal"));
        addUnique(base + QStringLiteral("-shm"));
        addUnique(base + QStringLiteral("-journal"));
        const QFileInfo fi(base);
        const QString dir = fi.absolutePath();
        if (role == DbFamilyRole::Local) {
            if (!dir.isEmpty()) {
                addUnique(dir + QStringLiteral("/local.lock"));
                addUnique(dir + QStringLiteral("/local.jsonl"));
            }
        } else if (role == DbFamilyRole::Registry) {
            addUnique(base + QStringLiteral(".lock"));
        }
    }
    return out;
}

bool dbPathsAlias(const QString &a, const QString &b,
                  DbFamilyRole aRole = DbFamilyRole::Generic,
                  DbFamilyRole bRole = DbFamilyRole::Generic) {
    if (a.isEmpty() || b.isEmpty())
        return false;
    const QStringList famA = expandDbFamily(a, aRole);
    const QStringList famB = expandDbFamily(b, bRole);
    for (const QString &fa : famA) {
        for (const QString &fb : famB) {
            if (sameFileOrPath(fa, fb))
                return true;
        }
    }
    return false;
}

bool verifyNoSymlinkOrHardlink(const QString &path, QString *errOut) {
    struct stat st {};
    const QByteArray raw = path.toLocal8Bit();
    if (::lstat(raw.constData(), &st) != 0) {
        if (errno == ENOENT)
            return true;
        if (errOut)
            *errOut = QStringLiteral("Cannot stat %1: %2").arg(path, QString::fromLocal8Bit(std::strerror(errno)));
        return false;
    }
    if (S_ISLNK(st.st_mode)) {
        if (errOut)
            *errOut = QStringLiteral("Refusing symlink path: %1").arg(path);
        return false;
    }
    if (!S_ISREG(st.st_mode)) {
        if (errOut)
            *errOut = QStringLiteral("Path is not a regular file: %1").arg(path);
        return false;
    }
    if (st.st_nlink > 1) {
        if (errOut)
            *errOut = QStringLiteral("Refusing hardlinked file: %1").arg(path);
        return false;
    }
    if (st.st_uid != ::geteuid()) {
        if (errOut)
            *errOut = QStringLiteral("Refusing file not owned by current user: %1").arg(path);
        return false;
    }
    return true;
}

bool validateDirAncestry(const QString &dirPath, QString *errOut, bool includeLeaf = false) {
    const QString abs = absoluteNormalizedPath(dirPath);
    if (abs.isEmpty() || !abs.startsWith('/')) {
        if (errOut)
            *errOut = QStringLiteral("Directory path must be absolute: %1").arg(dirPath);
        return false;
    }
    const uid_t myUid = ::geteuid();
    const QStringList parts = abs.split('/', Qt::SkipEmptyParts);
    const int limit = includeLeaf ? parts.size() : (parts.size() - 1);
    QString cur;
    for (int i = 0; i < limit; ++i) {
        cur += '/' + parts.at(i);
        struct stat st {};
        const QByteArray raw = cur.toLocal8Bit();
        if (::lstat(raw.constData(), &st) != 0) {
            if (errno == ENOENT)
                break;
            if (errOut)
                *errOut = QStringLiteral("Cannot inspect directory component %1: %2")
                              .arg(cur, QString::fromLocal8Bit(std::strerror(errno)));
            return false;
        }
        if (S_ISLNK(st.st_mode)) {
            if (includeLeaf && i == parts.size() - 1) {
                if (errOut)
                    *errOut = QStringLiteral("Refusing symlink directory: %1").arg(cur);
                return false;
            }
            if (st.st_uid == myUid) {
                if (errOut)
                    *errOut = QStringLiteral("Refusing symlink in directory ancestry: %1").arg(cur);
                return false;
            }
            if (st.st_uid != 0) {
                if (errOut)
                    *errOut = QStringLiteral("Refusing untrusted symlink in directory ancestry: %1").arg(cur);
                return false;
            }
            continue;
        }
        if (!S_ISDIR(st.st_mode)) {
            if (errOut)
                *errOut = QStringLiteral("Path component is not a directory: %1").arg(cur);
            return false;
        }
        if (st.st_uid != 0 && st.st_uid != myUid) {
            if (errOut)
                *errOut = QStringLiteral("Refusing untrusted owner on directory ancestor: %1").arg(cur);
            return false;
        }
        if ((st.st_mode & 0022) != 0 && !(st.st_mode & S_ISVTX)) {
            if (errOut)
                *errOut = QStringLiteral("Refusing group- or world-writable directory ancestor: %1").arg(cur);
            return false;
        }
    }
    return true;
}

bool verifySafeSqliteAndSidecars(const QString &dbPath, QString *errOut) {
    const QString dirPath = QFileInfo(absoluteNormalizedPath(dbPath)).path();
    if (!validateDirAncestry(dirPath, errOut))
        return false;
    struct stat dirSt {};
    if (::lstat(dirPath.toLocal8Bit().constData(), &dirSt) == 0) {
        if (S_ISLNK(dirSt.st_mode) || !S_ISDIR(dirSt.st_mode) || dirSt.st_uid != ::geteuid()) {
            if (errOut)
                *errOut = QStringLiteral("Unsafe database directory: %1").arg(dirPath);
            return false;
        }
        if ((dirSt.st_mode & 0022) != 0) {
            if (errOut)
                *errOut = QStringLiteral("Refusing group- or world-writable database directory: %1").arg(dirPath);
            return false;
        }
    }
    static const QStringList suffixes = {
        QString(),
        QStringLiteral("-wal"),
        QStringLiteral("-shm"),
        QStringLiteral("-journal"),
    };
    for (const QString &sfx : suffixes) {
        if (!verifyNoSymlinkOrHardlink(dbPath + sfx, errOut))
            return false;
    }
    return true;
}

uint snapshotSidecarMask(const QString &dbPath) {
    uint mask = 0;
    static const QStringList suffixes = {
        QStringLiteral("-wal"),
        QStringLiteral("-shm"),
        QStringLiteral("-journal"),
    };
    for (int i = 0; i < suffixes.size(); ++i) {
        struct stat st {};
        if (::lstat((dbPath + suffixes.at(i)).toLocal8Bit().constData(), &st) == 0)
            mask |= (1u << i);
    }
    return mask;
}

bool tightenNewSidecarPermissions(const QString &dbPath, uint preExistingMask, QString *errOut) {
    static const QStringList suffixes = {
        QStringLiteral("-wal"),
        QStringLiteral("-shm"),
        QStringLiteral("-journal"),
    };
    for (int i = 0; i < suffixes.size(); ++i) {
        const QString p = dbPath + suffixes.at(i);
        struct stat st {};
        const QByteArray raw = p.toLocal8Bit();
        if (::lstat(raw.constData(), &st) != 0) {
            if (errno == ENOENT)
                continue;
            if (errOut)
                *errOut = QStringLiteral("Cannot stat sidecar %1: %2").arg(p, QString::fromLocal8Bit(std::strerror(errno)));
            return false;
        }
        if (!verifyNoSymlinkOrHardlink(p, errOut))
            return false;
        if (!(preExistingMask & (1u << i))) {
            if (::chmod(raw.constData(), 0600) != 0) {
                if (errOut)
                    *errOut = QStringLiteral("Failed to set 0600 permissions on %1: %2")
                                  .arg(p, QString::fromLocal8Bit(std::strerror(errno)));
                return false;
            }
        }
    }
    return true;
}

bool ensurePrivateDirectory(const QString &dirPath, QString *errOut) {
    const QString abs = absoluteNormalizedPath(dirPath);
    if (!validateDirAncestry(abs, errOut))
        return false;

    const uid_t uid = ::geteuid();
    auto checkExistingDir = [&](const QString &p) -> bool {
        struct stat st {};
        const QByteArray raw = p.toLocal8Bit();
        if (::lstat(raw.constData(), &st) != 0) {
            if (errOut)
                *errOut = QStringLiteral("Cannot access directory %1: %2")
                              .arg(p, QString::fromLocal8Bit(std::strerror(errno)));
            return false;
        }
        if (S_ISLNK(st.st_mode)) {
            if (errOut)
                *errOut = QStringLiteral("Refusing symlink directory: %1").arg(p);
            return false;
        }
        if (!S_ISDIR(st.st_mode)) {
            if (errOut)
                *errOut = QStringLiteral("Path is not a directory: %1").arg(p);
            return false;
        }
        if (st.st_uid != uid) {
            if (errOut)
                *errOut = QStringLiteral("Refusing directory not owned by current user: %1").arg(p);
            return false;
        }
        if ((st.st_mode & 0022) != 0) {
            if (errOut)
                *errOut = QStringLiteral("Refusing group- or world-writable directory: %1").arg(p);
            return false;
        }
        return true;
    };

    struct stat existingSt {};
    if (::lstat(abs.toLocal8Bit().constData(), &existingSt) == 0)
        return checkExistingDir(abs);
    if (errno != ENOENT) {
        if (errOut)
            *errOut = QStringLiteral("Cannot access directory %1: %2")
                          .arg(abs, QString::fromLocal8Bit(std::strerror(errno)));
        return false;
    }

    const QStringList parts = abs.split('/', Qt::SkipEmptyParts);
    QString cur;
    for (const QString &part : parts) {
        cur += '/' + part;
        const QByteArray curRaw = cur.toLocal8Bit();
        struct stat st {};
        if (::lstat(curRaw.constData(), &st) == 0) {
            if (S_ISLNK(st.st_mode) || !S_ISDIR(st.st_mode)) {
                if (errOut)
                    *errOut = QStringLiteral("Unsafe directory ancestor: %1").arg(cur);
                return false;
            }
            continue;
        }
        if (errno != ENOENT) {
            if (errOut)
                *errOut = QStringLiteral("Cannot stat directory %1: %2")
                              .arg(cur, QString::fromLocal8Bit(std::strerror(errno)));
            return false;
        }
        bool createdNow = false;
        if (::mkdir(curRaw.constData(), 0700) == 0) {
            createdNow = true;
        } else if (errno != EEXIST) {
            if (errOut)
                *errOut = QStringLiteral("Failed to create directory %1: %2")
                              .arg(cur, QString::fromLocal8Bit(std::strerror(errno)));
            return false;
        }
        if (::lstat(curRaw.constData(), &st) != 0 || S_ISLNK(st.st_mode) || !S_ISDIR(st.st_mode)) {
            if (errOut)
                *errOut = QStringLiteral("Unsafe directory path: %1").arg(cur);
            return false;
        }
        if (createdNow && ::chmod(curRaw.constData(), 0700) != 0) {
            if (errOut)
                *errOut = QStringLiteral("Failed to set 0700 permissions on %1: %2")
                              .arg(cur, QString::fromLocal8Bit(std::strerror(errno)));
            return false;
        }
    }
    return checkExistingDir(abs);
}

class SafeDirHandle {
public:
    SafeDirHandle() = default;
    ~SafeDirHandle() { close(); }
    SafeDirHandle(const SafeDirHandle &) = delete;
    SafeDirHandle &operator=(const SafeDirHandle &) = delete;

    bool open(const QString &dirPath, QString *errOut) {
        close();
        const QString abs = absoluteNormalizedPath(dirPath);
        if (!ensurePrivateDirectory(abs, errOut))
            return false;
        const QByteArray raw = abs.toLocal8Bit();
        const int dfd = ::open(raw.constData(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        if (dfd < 0) {
            if (errOut)
                *errOut = QStringLiteral("Failed opening directory %1 safely: %2")
                              .arg(abs, QString::fromLocal8Bit(std::strerror(errno)));
            return false;
        }
        struct stat st {};
        if (::fstat(dfd, &st) != 0 || !S_ISDIR(st.st_mode) || st.st_uid != ::geteuid() || (st.st_mode & 0022) != 0) {
            ::close(dfd);
            if (errOut)
                *errOut = QStringLiteral("Directory failed safety check after open: %1").arg(abs);
            return false;
        }
        m_dfd = dfd;
        m_dirPath = abs;
        m_dirSt = st;
        return true;
    }

    bool checkFileAt(const QString &fileName, bool allowMissing, struct stat *stOut, QString *errOut) const {
        struct stat st {};
        if (::fstatat(m_dfd, fileName.toLocal8Bit().constData(), &st, AT_SYMLINK_NOFOLLOW) != 0) {
            if (errno == ENOENT && allowMissing)
                return true;
            if (errOut)
                *errOut = QStringLiteral("Cannot stat %1/%2: %3")
                              .arg(m_dirPath, fileName, QString::fromLocal8Bit(std::strerror(errno)));
            return false;
        }
        if (S_ISLNK(st.st_mode)) {
            if (errOut)
                *errOut = QStringLiteral("Refusing symlink path: %1/%2").arg(m_dirPath, fileName);
            return false;
        }
        if (!S_ISREG(st.st_mode) || st.st_nlink > 1 || st.st_uid != ::geteuid()) {
            if (errOut)
                *errOut = QStringLiteral("Refusing unsafe file: %1/%2").arg(m_dirPath, fileName);
            return false;
        }
        if (stOut)
            *stOut = st;
        return true;
    }

    bool openOrCreateDbFile(const QString &fileName, bool *existedNonempty, struct stat *stOut,
                            QString *errOut, bool exclusiveCreate = false) const {
        for (const QString &sfx : {QString(), QStringLiteral("-wal"), QStringLiteral("-shm"), QStringLiteral("-journal")}) {
            if (!checkFileAt(fileName + sfx, true, nullptr, errOut))
                return false;
        }
        const QByteArray nameBa = fileName.toLocal8Bit();
        int fd = ::openat(m_dfd, nameBa.constData(), O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
        if (fd >= 0) {
            if (::fchmod(fd, 0600) != 0) {
                const QString msg = QStringLiteral("Failed to set 0600 permissions on %1/%2: %3")
                                        .arg(m_dirPath, fileName, QString::fromLocal8Bit(std::strerror(errno)));
                ::close(fd);
                if (errOut)
                    *errOut = msg;
                return false;
            }
            struct stat st {};
            if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_nlink != 1 || st.st_uid != ::geteuid()) {
                ::close(fd);
                if (errOut)
                    *errOut = QStringLiteral("Created DB file failed safety verification: %1/%2").arg(m_dirPath, fileName);
                return false;
            }
            ::close(fd);
            if (existedNonempty)
                *existedNonempty = false;
            if (stOut)
                *stOut = st;
            return true;
        }
        if (exclusiveCreate) {
            if (errOut) {
                if (errno == EEXIST) {
                    *errOut = QStringLiteral("Local database appeared after draft opened; reload before saving");
                } else {
                    *errOut = QStringLiteral("Cannot exclusively create %1/%2 safely: %3")
                                  .arg(m_dirPath, fileName, QString::fromLocal8Bit(std::strerror(errno)));
                }
            }
            return false;
        }
        if (errno != EEXIST) {
            if (errOut)
                *errOut = QStringLiteral("Cannot open %1/%2 safely: %3")
                              .arg(m_dirPath, fileName, QString::fromLocal8Bit(std::strerror(errno)));
            return false;
        }
        fd = ::openat(m_dfd, nameBa.constData(), O_RDWR | O_NOFOLLOW | O_CLOEXEC);
        if (fd < 0) {
            if (errOut)
                *errOut = QStringLiteral("Cannot open existing %1/%2 safely: %3")
                              .arg(m_dirPath, fileName, QString::fromLocal8Bit(std::strerror(errno)));
            return false;
        }
        struct stat st {};
        if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_nlink != 1 || st.st_uid != ::geteuid()) {
            ::close(fd);
            if (errOut)
                *errOut = QStringLiteral("Existing DB file failed safety verification: %1/%2").arg(m_dirPath, fileName);
            return false;
        }
        ::close(fd);
        if (existedNonempty)
            *existedNonempty = (st.st_size > 0);
        if (stOut)
            *stOut = st;
        return true;
    }

    bool verifyAfterSqliteOpen(QSqlDatabase &db, const QString &fileName, const struct stat &stOpen, QString *errOut) const {
        struct stat dirNow {};
        if (::lstat(m_dirPath.toLocal8Bit().constData(), &dirNow) != 0
            || S_ISLNK(dirNow.st_mode)
            || dirNow.st_dev != m_dirSt.st_dev
            || dirNow.st_ino != m_dirSt.st_ino) {
            if (errOut)
                *errOut = QStringLiteral("Directory changed during database open: %1").arg(m_dirPath);
            return false;
        }
        QSqlQuery q(db);
        if (!q.exec("PRAGMA database_list")) {
            if (errOut)
                *errOut = QStringLiteral("Failed querying database_list: %1").arg(q.lastError().text());
            return false;
        }
        QString mainPath;
        while (q.next()) {
            if (q.value(1).toString() == QStringLiteral("main")) {
                mainPath = q.value(2).toString();
                break;
            }
        }
        const QString expectedPath = m_dirPath + "/" + fileName;
        if (mainPath.isEmpty() || absoluteNormalizedPath(mainPath) != expectedPath) {
            if (errOut)
                *errOut = QStringLiteral("SQLite opened unexpected file '%1' instead of '%2'").arg(mainPath, expectedPath);
            return false;
        }
        struct stat stLink {};
        if (!checkFileAt(fileName, false, &stLink, errOut))
            return false;
        if (stLink.st_dev != stOpen.st_dev || stLink.st_ino != stOpen.st_ino) {
            if (errOut)
                *errOut = QStringLiteral("Database file inode changed during open: %1").arg(expectedPath);
            return false;
        }
        const int fd = ::openat(m_dfd, fileName.toLocal8Bit().constData(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
        if (fd < 0) {
            if (errOut)
                *errOut = QStringLiteral("Cannot re-open %1 via dir descriptor: %2")
                              .arg(expectedPath, QString::fromLocal8Bit(std::strerror(errno)));
            return false;
        }
        struct stat stFd {};
        const bool okFd = (::fstat(fd, &stFd) == 0)
            && S_ISREG(stFd.st_mode)
            && stFd.st_nlink == 1
            && stFd.st_dev == stOpen.st_dev
            && stFd.st_ino == stOpen.st_ino;
        ::close(fd);
        if (!okFd) {
            if (errOut)
                *errOut = QStringLiteral("Database descriptor identity mismatch for %1").arg(expectedPath);
            return false;
        }
        return true;
    }

    QString dirPath() const { return m_dirPath; }

    void close() {
        if (m_dfd >= 0) {
            ::close(m_dfd);
            m_dfd = -1;
        }
    }

private:
    int m_dfd = -1;
    QString m_dirPath;
    struct stat m_dirSt {};
};

struct ProcFdInfo {
    quint64 dev = 0;
    quint64 ino = 0;
    QString linkPath;
    bool isDeleted = false;
};

thread_local int t_failProcFdCountdown = 0;
thread_local bool t_forceGitTopDirTimeout = false;
thread_local std::function<void()> t_beforeLocalLockAcquireHook;
thread_local std::function<void()> t_beforeLocalSaveLockHook;
thread_local std::function<void()> t_beforeMaintenanceLockAcquireHook;
thread_local std::function<void()> t_beforeMaintenanceLaunchHook;
thread_local std::function<void()> t_afterMaintenanceProcStartHook;
thread_local std::function<void()> t_beforeRemovePackLockAcquireHook;

QHash<int, ProcFdInfo> snapshotProcSelfFds(bool *okOut = nullptr) {
    if (okOut)
        *okOut = false;
    QHash<int, ProcFdInfo> out;
    if (t_failProcFdCountdown > 0 && --t_failProcFdCountdown == 0)
        return out;
    DIR *dp = ::opendir("/proc/self/fd");
    if (!dp)
        return out;
    const int dirFd = ::dirfd(dp);
    while (true) {
        errno = 0;
        struct dirent *ent = ::readdir(dp);
        if (!ent) {
            if (errno != 0) {
                ::closedir(dp);
                return {};
            }
            break;
        }
        if (ent->d_name[0] == '.')
            continue;
        char *endp = nullptr;
        const long val = std::strtol(ent->d_name, &endp, 10);
        if (!endp || *endp != '\0' || val < 3 || val > INT_MAX)
            continue;
        const int fd = static_cast<int>(val);
        if (fd == dirFd)
            continue;
        struct stat st {};
        if (::fstat(fd, &st) != 0) {
            ::closedir(dp);
            return {};
        }
        if (!S_ISREG(st.st_mode))
            continue;
        QString linkStr;
        bool deleted = false;
        char linkBuf[PATH_MAX + 32];
        const QByteArray procPath = QByteArray("/proc/self/fd/") + ent->d_name;
        const ssize_t n = ::readlink(procPath.constData(), linkBuf, sizeof(linkBuf) - 1);
        if (n <= 0) {
            ::closedir(dp);
            return {};
        }
        linkBuf[n] = '\0';
        linkStr = QString::fromLocal8Bit(linkBuf);
        if (linkStr.endsWith(QStringLiteral(" (deleted)"))) {
            deleted = true;
            linkStr.chop(10);
        }
        out.insert(fd, ProcFdInfo{
            static_cast<quint64>(st.st_dev),
            static_cast<quint64>(st.st_ino),
            linkStr,
            deleted,
        });
    }
    ::closedir(dp);
    if (okOut)
        *okOut = true;
    return out;
}

bool fdLinkMatchesTarget(const QString &linkPath, const QString &dirPath, const QString &fileName) {
    if (linkPath.isEmpty())
        return false;
    const QString cleanLink = absoluteNormalizedPath(linkPath);
    const QString expectedAbs = absoluteNormalizedPath(dirPath + "/" + fileName);
    const QString canonDir = QFileInfo(dirPath).canonicalFilePath();
    const QString expectedCanon = canonDir.isEmpty() ? expectedAbs : absoluteNormalizedPath(canonDir + "/" + fileName);
    return cleanLink == expectedAbs || cleanLink == expectedCanon;
}

bool verifySidecarFdInfo(const SafeDirHandle &dirHandle, const QString &dbFileName,
                         const ProcFdInfo &info, QString *errOut) {
    static const QStringList sidecars = {
        QStringLiteral("-wal"),
        QStringLiteral("-shm"),
        QStringLiteral("-journal"),
    };
    const QString dirPath = dirHandle.dirPath();
    if (info.isDeleted) {
        if (fdLinkMatchesTarget(info.linkPath, dirPath, dbFileName)) {
            if (errOut)
                *errOut = QStringLiteral("SQLite holds deleted descriptor for %1").arg(dbFileName);
            return false;
        }
        for (const QString &sfx : sidecars) {
            if (fdLinkMatchesTarget(info.linkPath, dirPath, dbFileName + sfx)) {
                if (errOut)
                    *errOut = QStringLiteral("SQLite holds deleted sidecar descriptor for %1%2").arg(dbFileName, sfx);
                return false;
            }
        }
    }
    for (const QString &sfx : sidecars) {
        const QString scName = dbFileName + sfx;
        if (fdLinkMatchesTarget(info.linkPath, dirPath, scName)) {
            struct stat scSt {};
            if (!dirHandle.checkFileAt(scName, false, &scSt, errOut))
                return false;
            if (info.dev != static_cast<quint64>(scSt.st_dev)
                || info.ino != static_cast<quint64>(scSt.st_ino)) {
                if (errOut)
                    *errOut = QStringLiteral("SQLite sidecar descriptor mismatch for %1").arg(scName);
                return false;
            }
        }
    }
    return true;
}

bool verifyNewSqliteFd(const QHash<int, ProcFdInfo> &beforeFds,
                       const QHash<int, ProcFdInfo> &afterFds,
                       const SafeDirHandle &dirHandle,
                       const QString &dbFileName,
                       const struct stat &expectedSt,
                       QPair<quint64, quint64> *matchedDevInoOut,
                       QString *errOut) {
    const quint64 wantDev = static_cast<quint64>(expectedSt.st_dev);
    const quint64 wantIno = static_cast<quint64>(expectedSt.st_ino);
    const QString dirPath = dirHandle.dirPath();
    bool matchedMain = false;
    bool reusedExistingMain = false;
    bool unexpectedNewRegularFd = false;

    for (auto it = afterFds.constBegin(); it != afterFds.constEnd(); ++it) {
        const int fd = it.key();
        const ProcFdInfo &info = it.value();
        const bool hadBefore = beforeFds.contains(fd);
        const bool sameBefore = hadBefore
            && beforeFds.value(fd).dev == info.dev
            && beforeFds.value(fd).ino == info.ino
            && beforeFds.value(fd).isDeleted == info.isDeleted;
        if (sameBefore) {
            if (info.dev == wantDev && info.ino == wantIno) {
                if (info.isDeleted) {
                    if (errOut)
                        *errOut = QStringLiteral("SQLite holds deleted descriptor for %1").arg(dbFileName);
                    return false;
                }
                reusedExistingMain = true;
            }
            continue;
        }

        if (!verifySidecarFdInfo(dirHandle, dbFileName, info, errOut))
            return false;

        if (info.dev == wantDev && info.ino == wantIno) {
            if (info.isDeleted) {
                if (errOut)
                    *errOut = QStringLiteral("SQLite opened deleted file descriptor for %1").arg(dbFileName);
                return false;
            }
            matchedMain = true;
        } else if (fdLinkMatchesTarget(info.linkPath, dirPath, dbFileName)
                   || QFileInfo(info.linkPath).fileName() == dbFileName) {
            if (errOut)
                *errOut = QStringLiteral("SQLite opened mismatched descriptor inode for %1").arg(dbFileName);
            return false;
        } else {
            const bool isSidecar = fdLinkMatchesTarget(info.linkPath, dirPath, dbFileName + QStringLiteral("-wal"))
                || fdLinkMatchesTarget(info.linkPath, dirPath, dbFileName + QStringLiteral("-shm"))
                || fdLinkMatchesTarget(info.linkPath, dirPath, dbFileName + QStringLiteral("-journal"));
            if (!isSidecar)
                unexpectedNewRegularFd = true;
        }
    }
    if (!matchedMain && !(reusedExistingMain && !unexpectedNewRegularFd)) {
        if (errOut)
            *errOut = QStringLiteral("SQLite did not open expected backing file descriptor inode");
        return false;
    }
    if (matchedDevInoOut)
        *matchedDevInoOut = qMakePair(wantDev, wantIno);
    return true;
}

bool verifyExistingSqliteFdAlive(const SafeDirHandle &dirHandle,
                                 const QString &dbFileName,
                                 const struct stat &expectedSt,
                                 const QPair<quint64, quint64> &recordedDevIno,
                                 QString *errOut) {
    const quint64 wantDev = static_cast<quint64>(expectedSt.st_dev);
    const quint64 wantIno = static_cast<quint64>(expectedSt.st_ino);
    const QPair<quint64, quint64> target = qMakePair(wantDev, wantIno);
    if (recordedDevIno != target) {
        if (errOut)
            *errOut = QStringLiteral("Active SQLite connection inode no longer matches directory entry");
        return false;
    }
    bool snapOk = false;
    const QHash<int, ProcFdInfo> nowFds = snapshotProcSelfFds(&snapOk);
    if (!snapOk) {
        if (errOut)
            *errOut = QStringLiteral("Failed inspecting /proc/self/fd for active SQLite connection");
        return false;
    }
    bool foundMain = false;
    for (auto it = nowFds.constBegin(); it != nowFds.constEnd(); ++it) {
        const ProcFdInfo &info = it.value();
        if (!verifySidecarFdInfo(dirHandle, dbFileName, info, errOut))
            return false;
        if (info.dev == wantDev && info.ino == wantIno) {
            if (info.isDeleted) {
                if (errOut)
                    *errOut = QStringLiteral("Active SQLite file descriptor was deleted");
                return false;
            }
            foundMain = true;
        }
    }
    if (!foundMain) {
        if (errOut)
            *errOut = QStringLiteral("Active SQLite file descriptor missing from /proc/self/fd");
        return false;
    }
    return true;
}

bool recordOpenSidecarDevInos(const SafeDirHandle &dirHandle, const QString &dbFileName,
                                QHash<QString, QPair<quint64, quint64>> *out, QString *errOut = nullptr) {
    if (!out)
        return true;
    static const QStringList sidecars = {
        QStringLiteral("-wal"),
        QStringLiteral("-shm"),
        QStringLiteral("-journal"),
    };
    bool snapOk = false;
    const QHash<int, ProcFdInfo> nowFds = snapshotProcSelfFds(&snapOk);
    if (!snapOk) {
        if (errOut)
            *errOut = QStringLiteral("Failed inspecting open file descriptors for SQLite sidecars");
        return false;
    }

    // UI F68: Never drop previously tracked identities while still open; prune only closed descriptors.
    for (auto it = out->begin(); it != out->end();) {
        const QString &sfx = it.key();
        const QPair<quint64, quint64> &want = it.value();
        const QString scName = dbFileName + sfx;
        bool stillOpen = false;
        for (auto fit = nowFds.constBegin(); fit != nowFds.constEnd(); ++fit) {
            const ProcFdInfo &info = fit.value();
            if (info.dev != want.first || info.ino != want.second)
                continue;
            stillOpen = true;
            if (info.isDeleted) {
                if (errOut)
                    *errOut = QStringLiteral("Active SQLite holds deleted sidecar descriptor for %1").arg(scName);
                return false;
            }
            if (!fdLinkMatchesTarget(info.linkPath, dirHandle.dirPath(), scName)) {
                if (errOut)
                    *errOut = QStringLiteral("Active SQLite sidecar %1 moved or renamed").arg(scName);
                return false;
            }
            struct stat scSt {};
            if (!dirHandle.checkFileAt(scName, false, &scSt, errOut))
                return false;
            if (static_cast<quint64>(scSt.st_dev) != want.first
                || static_cast<quint64>(scSt.st_ino) != want.second) {
                if (errOut)
                    *errOut = QStringLiteral("Active SQLite sidecar %1 replaced").arg(scName);
                return false;
            }
        }
        if (!stillOpen)
            it = out->erase(it);
        else
            ++it;
    }

    for (const QString &sfx : sidecars) {
        const QString scName = dbFileName + sfx;
        for (auto it = nowFds.constBegin(); it != nowFds.constEnd(); ++it) {
            const ProcFdInfo &info = it.value();
            if (!fdLinkMatchesTarget(info.linkPath, dirHandle.dirPath(), scName))
                continue;
            if (info.isDeleted) {
                if (errOut)
                    *errOut = QStringLiteral("Active SQLite holds deleted sidecar descriptor for %1").arg(scName);
                return false;
            }
            struct stat scSt {};
            if (!dirHandle.checkFileAt(scName, false, &scSt, errOut))
                return false;
            if (info.dev == static_cast<quint64>(scSt.st_dev)
                && info.ino == static_cast<quint64>(scSt.st_ino)) {
                out->insert(sfx, qMakePair(info.dev, info.ino));
            }
            break;
        }
    }
    return true;
}

bool verifyTrackedSidecarDevInos(const SafeDirHandle &dirHandle, const QString &dbFileName,
                                 const QHash<QString, QPair<quint64, quint64>> &tracked,
                                 QString *errOut) {
    if (tracked.isEmpty())
        return true;
    bool snapOk = false;
    const QHash<int, ProcFdInfo> nowFds = snapshotProcSelfFds(&snapOk);
    if (!snapOk) {
        if (errOut)
            *errOut = QStringLiteral("Failed inspecting open file descriptors for tracked SQLite sidecars");
        return false;
    }
    for (auto it = tracked.constBegin(); it != tracked.constEnd(); ++it) {
        const QString &sfx = it.key();
        const QPair<quint64, quint64> &want = it.value();
        const QString scName = dbFileName + sfx;
        for (auto fit = nowFds.constBegin(); fit != nowFds.constEnd(); ++fit) {
            const ProcFdInfo &info = fit.value();
            if (info.dev != want.first || info.ino != want.second)
                continue;
            if (info.isDeleted) {
                if (errOut)
                    *errOut = QStringLiteral("Active SQLite holds deleted sidecar descriptor for %1").arg(scName);
                return false;
            }
            if (!fdLinkMatchesTarget(info.linkPath, dirHandle.dirPath(), scName)) {
                if (errOut)
                    *errOut = QStringLiteral("Active SQLite sidecar %1 moved or renamed").arg(scName);
                return false;
            }
            struct stat scSt {};
            if (!dirHandle.checkFileAt(scName, false, &scSt, errOut))
                return false;
            if (static_cast<quint64>(scSt.st_dev) != want.first
                || static_cast<quint64>(scSt.st_ino) != want.second) {
                if (errOut)
                    *errOut = QStringLiteral("Active SQLite sidecar %1 replaced").arg(scName);
                return false;
            }
        }
    }
    return true;
}

class AdvisoryFileLock {
public:
    AdvisoryFileLock() = default;
    ~AdvisoryFileLock() { unlock(); }
    AdvisoryFileLock(const AdvisoryFileLock &) = delete;
    AdvisoryFileLock &operator=(const AdvisoryFileLock &) = delete;

    bool lockForLocalDb(const QString &localDbPath, QString *errOut) {
        const QString absLoc = absoluteNormalizedPath(localDbPath);
        const QString dirPath = QFileInfo(absLoc).path();
        return lockPath(dirPath, dirPath + "/local.lock", errOut);
    }

    bool lockForRegistry(const QString &registryPath, QString *errOut) {
        const QString absReg = absoluteNormalizedPath(registryPath);
        const QString dirPath = QFileInfo(absReg).path();
        return lockPath(dirPath, absReg + ".lock", errOut);
    }

    bool lockPath(const QString &dirPath, const QString &lockPathStr, QString *errOut) {
        unlock();
        if (!ensurePrivateDirectory(dirPath, errOut))
            return false;
        if (!verifyNoSymlinkOrHardlink(lockPathStr, errOut))
            return false;
        const QByteArray raw = lockPathStr.toLocal8Bit();
        const int fd = ::open(raw.constData(), O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0600);
        if (fd < 0) {
            if (errOut)
                *errOut = QStringLiteral("Failed to open lock %1: %2").arg(lockPathStr, QString::fromLocal8Bit(std::strerror(errno)));
            return false;
        }
        struct stat st {};
        if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_nlink > 1 || st.st_uid != ::geteuid()) {
            ::close(fd);
            if (errOut)
                *errOut = QStringLiteral("Unsafe lock file: %1").arg(lockPathStr);
            return false;
        }
        if (::fchmod(fd, 0600) != 0) {
            ::close(fd);
            if (errOut)
                *errOut = QStringLiteral("Failed to set permissions on lock %1: %2")
                              .arg(lockPathStr, QString::fromLocal8Bit(std::strerror(errno)));
            return false;
        }

        int timeoutMs = 5000;
        if (qEnvironmentVariableIsSet("OPINIONATED_LOCK_TIMEOUT_MS")) {
            bool okInt = false;
            const int envMs = qEnvironmentVariableIntValue("OPINIONATED_LOCK_TIMEOUT_MS", &okInt);
            if (okInt && envMs >= 20 && envMs <= 30000)
                timeoutMs = envMs;
        }
        const QDeadlineTimer deadline(timeoutMs);
        while (::flock(fd, LOCK_EX | LOCK_NB) != 0) {
            if (errno == EINTR)
                continue;
            if (errno == EWOULDBLOCK || errno == EAGAIN) {
                if (deadline.hasExpired()) {
                    ::close(fd);
                    if (errOut)
                        *errOut = QStringLiteral("Lock busy on %1 after %2ms").arg(lockPathStr).arg(timeoutMs);
                    return false;
                }
                QThread::msleep(20);
                continue;
            }
            ::close(fd);
            if (errOut)
                *errOut = QStringLiteral("Failed to lock %1: %2").arg(lockPathStr, QString::fromLocal8Bit(std::strerror(errno)));
            return false;
        }

        struct stat stAfter {};
        if (::lstat(raw.constData(), &stAfter) != 0
            || S_ISLNK(stAfter.st_mode)
            || !S_ISREG(stAfter.st_mode)
            || stAfter.st_nlink != 1
            || stAfter.st_uid != ::geteuid()
            || stAfter.st_dev != st.st_dev
            || stAfter.st_ino != st.st_ino) {
            ::flock(fd, LOCK_UN);
            ::close(fd);
            if (errOut)
                *errOut = QStringLiteral("Lock file changed while acquiring lock: %1").arg(lockPathStr);
            return false;
        }
        m_fd = fd;
        return true;
    }

    void unlock() {
        if (m_fd >= 0) {
            ::flock(m_fd, LOCK_UN);
            ::close(m_fd);
            m_fd = -1;
        }
    }

private:
    int m_fd = -1;
};

QString escapeLike(const QString &raw) {
    QString out = raw;
    out.replace('\\', QStringLiteral("\\\\"));
    out.replace('%', QStringLiteral("\\%"));
    out.replace('_', QStringLiteral("\\_"));
    return out;
}

QString firstNonEmptyLine(const QString &text, int limit = 120) {
    for (const QString &raw : text.split('\n')) {
        QString line = raw.trimmed();
        while (line.startsWith('#'))
            line.remove(0, 1);
        line = line.trimmed();
        if (!line.isEmpty())
            return line.size() > limit ? (line.left(limit - 3) + "...") : line;
    }
    return {};
}

QString normalizeTags(const QString &raw) {
    static const QRegularExpression sep(QStringLiteral("[\\s,]+"));
    QStringList out;
    QSet<QString> seen;
    for (const QString &part : raw.split(sep, Qt::SkipEmptyParts)) {
        const QString trimmed = part.trimmed();
        if (trimmed.isEmpty())
            continue;
        const QString clean = trimmed.startsWith(QStringLiteral("import-file:"))
            ? trimmed
            : trimmed.toLower();
        if (!seen.contains(clean)) {
            seen.insert(clean);
            out << clean;
        }
    }
    return out.join(' ');
}

QStringList queryTokens(const QString &raw) {
    if (raw.trimmed().isEmpty())
        return {};
    static const QSet<QString> stop = {
        "a", "an", "and", "are", "as", "at", "be", "by", "for", "from",
        "in", "is", "it", "of", "on", "or", "the", "this", "to", "with",
    };
    QStringList all;
    QStringList filtered;
    const QString tmpName = QStringLiteral("opinionated_tok_%1").arg(g_connSeq.fetch_add(1));
    {
        QSqlDatabase mem = QSqlDatabase::addDatabase("QSQLITE", tmpName);
        mem.setDatabaseName(QStringLiteral(":memory:"));
        if (mem.open()) {
            QSqlQuery q(mem);
            if (q.exec("CREATE VIRTUAL TABLE tok_fts USING fts5(txt, tokenize = \"unicode61 remove_diacritics 2\")")
                && q.exec("CREATE VIRTUAL TABLE tok_v USING fts5vocab(tok_fts, instance)")) {
                QSqlQuery ins(mem);
                ins.prepare("INSERT INTO tok_fts(txt) VALUES (?)");
                ins.addBindValue(raw);
                if (ins.exec() && q.exec("SELECT term FROM tok_v ORDER BY offset ASC")) {
                    while (q.next()) {
                        const QString tok = q.value(0).toString();
                        if (tok.isEmpty())
                            continue;
                        all << tok;
                        if (!stop.contains(tok.toLower()))
                            filtered << tok;
                    }
                }
            }
            mem.close();
        }
    }
    QSqlDatabase::removeDatabase(tmpName);
    return filtered.isEmpty() ? all : filtered;
}

bool readMetaTableTextOnly(QSqlDatabase &db, QHash<QString, QString> *metaOut, QString *errOut = nullptr) {
    metaOut->clear();
    QSqlQuery q(db);
    if (!q.exec("SELECT typeof(key), typeof(value), CAST(key AS BLOB), CAST(value AS BLOB) FROM meta")) {
        if (errOut)
            *errOut = QStringLiteral("Failed reading upstream.db meta");
        return false;
    }
    while (q.next()) {
        if (q.value(0).toString() != QLatin1String("text")
            || q.value(1).toString() != QLatin1String("text")) {
            metaOut->clear();
            if (errOut)
                *errOut = QStringLiteral("upstream.db meta contains non-text row");
            return false;
        }
        const QByteArray rawKey = q.value(2).toByteArray();
        const QByteArray rawVal = q.value(3).toByteArray();
        if (!isValidUtf8Bytes(rawKey) || !isValidUtf8Bytes(rawVal)) {
            metaOut->clear();
            if (errOut)
                *errOut = QStringLiteral("upstream.db meta contains invalid UTF-8 text");
            return false;
        }
        metaOut->insert(QString::fromUtf8(rawKey), QString::fromUtf8(rawVal));
    }
    return true;
}

QHash<QString, QString> readUpstreamMeta(const QString &dbPath) {
    QHash<QString, QString> meta;
    if (dbPath.isEmpty() || !QFileInfo::exists(dbPath))
        return meta;
    const QString tmpName = QStringLiteral("opinionated_meta_%1").arg(g_connSeq.fetch_add(1));
    {
        QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", tmpName);
        db.setDatabaseName(dbPath);
        db.setConnectOptions("QSQLITE_OPEN_READONLY");
        if (db.open()) {
            readMetaTableTextOnly(db, &meta);
            db.close();
        }
    }
    QSqlDatabase::removeDatabase(tmpName);
    return meta;
}

QString parseExpectedRoutersMeta(const QHash<QString, QString> &meta) {
    const QString rawJson = meta.value("expected_routers_json").trimmed();
    if (rawJson.isEmpty())
        return {};
    const QJsonDocument doc = QJsonDocument::fromJson(rawJson.toUtf8());
    if (!doc.isArray())
        return {};
    QStringList routers;
    QSet<QString> seen;
    for (const QJsonValue &val : doc.array()) {
        const QString item = val.toString().trimmed();
        if (isValidSlug(item) && !seen.contains(item)) {
            seen.insert(item);
            routers << item;
        }
    }
    return routers.join(',');
}

bool isRenderedPackRootDir(const QString &packRoot) {
    if (packRoot.isEmpty())
        return false;
    const QString absRoot = absoluteNormalizedPath(packRoot);
    const QFileInfo rootFi(absRoot);
    if (!rootFi.exists() || !rootFi.isDir())
        return false;
    const QString canonRoot = rootFi.canonicalFilePath();
    if (canonRoot.isEmpty())
        return false;
    const QFileInfo mf(canonRoot + "/.skillpack-manifest.json");
    return mf.exists() || mf.isSymLink();
}

bool isValidPackRootDir(const QString &packRoot) {
    if (!isRenderedPackRootDir(packRoot))
        return false;
    const QString canonRoot = QFileInfo(absoluteNormalizedPath(packRoot)).canonicalFilePath();
    const QFileInfo mf(canonRoot + "/.skillpack-manifest.json");
    const QFileInfo inst(canonRoot + "/install.sh");
    QString err;
    return mf.exists() && mf.isFile() && !mf.isSymLink()
        && inst.exists() && inst.isFile() && !inst.isSymLink()
        && verifyNoSymlinkOrHardlink(inst.absoluteFilePath(), &err)
        && inst.canonicalFilePath() == canonRoot + "/install.sh";
}

QString findAncestorRenderedPackRoot(const QString &startPath, QSet<QString> *checkedDirs = nullptr) {
    if (startPath.isEmpty())
        return {};
    const QString absPath = absoluteNormalizedPath(startPath);
    if (absPath.isEmpty())
        return {};
    QDir dir(QFileInfo(absPath).path());
    while (!dir.path().isEmpty()) {
        const QString cur = dir.absolutePath();
        if (checkedDirs) {
            if (checkedDirs->contains(cur))
                break;
            checkedDirs->insert(cur);
        }
        if (isRenderedPackRootDir(cur))
            return QFileInfo(cur).canonicalFilePath();
        if (!dir.cdUp() || dir.absolutePath() == cur)
            break;
    }
    return {};
}

// F82: Probe canonical target ancestors AND every lexical ancestor + its resolved target ancestors.
QString findRenderedPackRootFromUpstream(const QString &upstreamDb) {
    if (upstreamDb.isEmpty())
        return {};
    const QString absUp = absoluteNormalizedPath(upstreamDb);
    QSet<QString> checkedDirs;
    const QString canonUp = QFileInfo(absUp).canonicalFilePath();
    if (!canonUp.isEmpty()) {
        const QString fromCanon = findAncestorRenderedPackRoot(canonUp, &checkedDirs);
        if (!fromCanon.isEmpty())
            return fromCanon;
    }
    QDir dir(QFileInfo(absUp).path());
    while (!dir.path().isEmpty()) {
        const QString cur = dir.absolutePath();
        if (!checkedDirs.contains(cur)) {
            checkedDirs.insert(cur);
            if (isRenderedPackRootDir(cur))
                return QFileInfo(cur).canonicalFilePath();
        }
        const QString canonCur = QFileInfo(cur).canonicalFilePath();
        if (!canonCur.isEmpty()) {
            const QString fromCanonAnc = findAncestorRenderedPackRoot(canonCur + QStringLiteral("/_probe_"), &checkedDirs);
            if (!fromCanonAnc.isEmpty())
                return fromCanonAnc;
        }
        if (!dir.cdUp() || dir.absolutePath() == cur)
            break;
    }
    return {};
}

// F4 + Core F24: pack_root MUST be the exact immediate parent of <skill_name> (skillDir.parent).
QString findPackRoot(const QString &skillDir) {
    const QString canonSkill = QFileInfo(skillDir).canonicalFilePath();
    if (canonSkill.isEmpty())
        return {};
    const QString cand = QDir::cleanPath(canonSkill + "/..");
    const QString canonRoot = QFileInfo(cand).canonicalFilePath();
    if (canonRoot.isEmpty() || !canonSkill.startsWith(canonRoot + "/"))
        return {};
    if (QFileInfo(canonSkill).path() != canonRoot)
        return {};
    return isValidPackRootDir(canonRoot) ? canonRoot : QString();
}

QString findPackCliPath(const QString &skillDir, const QString &cliName) {
    if (!isValidSlug(cliName))
        return {};
    const QString canonSkill = QFileInfo(skillDir).canonicalFilePath();
    if (canonSkill.isEmpty())
        return {};
    const QString canonRoot = findPackRoot(canonSkill);
    if (canonRoot.isEmpty())
        return {};

    const QString localScript = canonSkill + "/scripts/" + cliName;
    const QFileInfo fi(localScript);
    if (!fi.exists() || !fi.isFile() || !fi.isExecutable())
        return {};
    const QString canon = fi.canonicalFilePath();
    if (!canon.isEmpty() && canon == canonSkill + "/scripts/" + cliName)
        return canon;
    return {};
}

struct ManifestPackIdentity {
    QString packId;
    QString skillName;
    QString cliName;
    QString envPrefix;
    QString packDir;
    QString upstreamRepo;
    bool loaded = false;
    bool hasPackConfig = false;
    bool manifestInvalid = false;
    QString error;
};

bool readSafeAbsolutePackJsonBytes(const QString &packPathRaw, QByteArray *bytesOut) {
    if (bytesOut)
        bytesOut->clear();
    if (packPathRaw.isEmpty() || packPathRaw.contains(QChar('\0'))
        || !packPathRaw.startsWith('/') || packPathRaw.endsWith('/')) {
        return false;
    }
    const QStringList parts = packPathRaw.mid(1).split('/', Qt::KeepEmptyParts);
    if (parts.isEmpty())
        return false;
    for (const QString &comp : parts) {
        if (comp.isEmpty() || comp == QLatin1String(".") || comp == QLatin1String(".."))
            return false;
    }

    const uid_t myUid = ::geteuid();
    auto checkDirFd = [myUid](int fd) -> bool {
        struct stat st {};
        if (::fstat(fd, &st) != 0 || !S_ISDIR(st.st_mode))
            return false;
        if (st.st_uid != 0 && st.st_uid != myUid)
            return false;
        if ((st.st_mode & 0022) != 0 && !(st.st_mode & S_ISVTX))
            return false;
        return true;
    };

    int dirFd = ::open("/", O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (dirFd < 0)
        return false;
    if (!checkDirFd(dirFd)) {
        ::close(dirFd);
        return false;
    }
    for (int i = 0; i < parts.size() - 1; ++i) {
        const QByteArray compBa = parts.at(i).toLocal8Bit();
        const int nextFd = ::openat(dirFd, compBa.constData(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        ::close(dirFd);
        if (nextFd < 0)
            return false;
        dirFd = nextFd;
        if (!checkDirFd(dirFd)) {
            ::close(dirFd);
            return false;
        }
    }

    const QByteArray leafBa = parts.last().toLocal8Bit();
    const int fileFd = ::openat(dirFd, leafBa.constData(), O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    ::close(dirFd);
    if (fileFd < 0)
        return false;

    struct stat st {};
    if (::fstat(fileFd, &st) != 0
        || !S_ISREG(st.st_mode)
        || st.st_nlink != 1
        || st.st_uid != myUid
        || st.st_size < 0
        || st.st_size > 1048576) {
        ::close(fileFd);
        return false;
    }

    QByteArray buf;
    buf.reserve(static_cast<int>(st.st_size));
    char chunk[8192];
    while (buf.size() <= 1048576) {
        const ssize_t n = ::read(fileFd, chunk, sizeof(chunk));
        if (n > 0) {
            buf.append(chunk, static_cast<int>(n));
        } else if (n == 0) {
            break;
        } else if (errno == EINTR) {
            continue;
        } else {
            ::close(fileFd);
            return false;
        }
    }
    ::close(fileFd);
    if (buf.size() > 1048576)
        return false;
    if (bytesOut)
        *bytesOut = buf;
    return true;
}

struct PackConfigIdentity {
    QString packId;
    QString skillName;
    QString cliName;
    QString envPrefix;
    QString upstreamRepo;
};

QString derivePackIdFromConfig(const QJsonObject &packCfg) {
    if (packCfg.contains(QStringLiteral("pack_id"))) {
        const QJsonValue v = packCfg.value(QStringLiteral("pack_id"));
        if (!v.isString() || !isValidPackId(v.toString()))
            return {};
        return v.toString();
    }
    static const QRegularExpression nonAlnum(QStringLiteral("[^a-z0-9]+"));
    for (const QString &key : {QStringLiteral("product"), QStringLiteral("skill_name")}) {
        const QJsonValue v = packCfg.value(key);
        if (!v.isString())
            continue;
        const QString raw = v.toString().trimmed();
        if (raw.isEmpty())
            continue;
        QString cand = raw.toLower().replace(nonAlnum, QStringLiteral("-"));
        while (cand.startsWith('-'))
            cand.remove(0, 1);
        while (cand.endsWith('-'))
            cand.chop(1);
        cand = cand.left(128);
        while (cand.startsWith('-'))
            cand.remove(0, 1);
        while (cand.endsWith('-'))
            cand.chop(1);
        if (isValidPackId(cand))
            return cand;
    }
    return QStringLiteral("opinionated-pack");
}

bool extractPackConfigIdentity(const QJsonObject &cfg, PackConfigIdentity *out, QString *errOut) {
    const QJsonValue skVal = cfg.value(QStringLiteral("skill_name"));
    const QJsonValue clVal = cfg.value(QStringLiteral("cli_name"));
    if (!skVal.isString() || !isValidSlug(skVal.toString())) {
        if (errOut)
            *errOut = QStringLiteral("Pack config skill_name missing or invalid");
        return false;
    }
    if (!clVal.isString() || !isValidSlug(clVal.toString())) {
        if (errOut)
            *errOut = QStringLiteral("Pack config cli_name missing or invalid");
        return false;
    }
    QString pid;
    if (cfg.contains(QStringLiteral("pack_id"))) {
        const QJsonValue pidVal = cfg.value(QStringLiteral("pack_id"));
        if (!pidVal.isString() || !isValidPackId(pidVal.toString())) {
            if (errOut)
                *errOut = QStringLiteral("Pack config pack_id invalid");
            return false;
        }
        pid = pidVal.toString();
    } else {
        pid = derivePackIdFromConfig(cfg);
        if (pid.isEmpty()) {
            if (errOut)
                *errOut = QStringLiteral("Pack config pack_id derivation failed");
            return false;
        }
    }
    QString ep;
    if (cfg.contains(QStringLiteral("env_prefix"))) {
        const QJsonValue epVal = cfg.value(QStringLiteral("env_prefix"));
        if (!epVal.isString() || !isValidEnvPrefix(epVal.toString())) {
            if (errOut)
                *errOut = QStringLiteral("Pack config env_prefix invalid");
            return false;
        }
        ep = epVal.toString();
    } else {
        ep = deriveEnvPrefix(clVal.toString());
    }
    QString ur;
    if (cfg.contains(QStringLiteral("upstream_repo")) && !cfg.value(QStringLiteral("upstream_repo")).isNull()) {
        const QJsonValue urVal = cfg.value(QStringLiteral("upstream_repo"));
        if (!urVal.isString()) {
            if (errOut)
                *errOut = QStringLiteral("Pack config upstream_repo invalid");
            return false;
        }
        const QString trimmedUr = urVal.toString().trimmed();
        if (!trimmedUr.isEmpty()) {
            if (!isValidRepoSlug(trimmedUr)) {
                if (errOut)
                    *errOut = QStringLiteral("Pack config upstream_repo invalid");
                return false;
            }
            ur = trimmedUr;
        }
    }
    if (out) {
        out->packId = pid;
        out->skillName = skVal.toString();
        out->cliName = clVal.toString();
        out->envPrefix = ep;
        out->upstreamRepo = ur;
    }
    return true;
}

ManifestPackIdentity readPackManifestIdentity(const QString &canonRoot) {
    ManifestPackIdentity out;
    if (canonRoot.isEmpty()) {
        out.manifestInvalid = true;
        out.error = QStringLiteral("Invalid pack_root path");
        return out;
    }
    const QString mfPath = canonRoot + QStringLiteral("/.skillpack-manifest.json");
    QString err;
    if (!QFileInfo::exists(mfPath) || !verifyNoSymlinkOrHardlink(mfPath, &err)) {
        out.manifestInvalid = true;
        out.error = err.isEmpty() ? QStringLiteral("Pack manifest missing or unsafe") : err;
        return out;
    }
    QFile mf(mfPath);
    if (mf.size() > 1048576 || !mf.open(QIODevice::ReadOnly)) {
        out.manifestInvalid = true;
        out.error = QStringLiteral("Pack manifest unreadable or oversized");
        return out;
    }
    QJsonParseError jerr;
    const QJsonDocument doc = QJsonDocument::fromJson(mf.read(1048577), &jerr);
    if (jerr.error != QJsonParseError::NoError || !doc.isObject()) {
        out.manifestInvalid = true;
        out.error = QStringLiteral("Pack manifest contains malformed JSON");
        return out;
    }
    out.loaded = true;
    const QJsonObject obj = doc.object();

    // UI F76: Mirror core _validate_manifest_data().
    if (obj.contains(QStringLiteral("schema_version"))) {
        const QJsonValue sv = obj.value(QStringLiteral("schema_version"));
        if (!sv.isDouble() || sv.isBool() || sv.toDouble() != 1.0) {
            out.manifestInvalid = true;
            out.error = QStringLiteral("Invalid pack manifest schema_version");
            return out;
        }
    }
    if (obj.contains(QStringLiteral("routers"))) {
        const QJsonValue rv = obj.value(QStringLiteral("routers"));
        if (!rv.isObject()) {
            out.manifestInvalid = true;
            out.error = QStringLiteral("Invalid pack manifest routers");
            return out;
        }
        const QJsonObject ro = rv.toObject();
        for (auto it = ro.constBegin(); it != ro.constEnd(); ++it) {
            if (!it.value().isString()) {
                out.manifestInvalid = true;
                out.error = QStringLiteral("Invalid pack manifest routers entry");
                return out;
            }
        }
    }

    const bool hasBuildConfig = obj.contains(QStringLiteral("build_config"));
    QJsonObject bc;
    if (hasBuildConfig) {
        const QJsonValue bcVal = obj.value(QStringLiteral("build_config"));
        if (!bcVal.isObject()) {
            out.manifestInvalid = true;
            out.error = QStringLiteral("Pack manifest build_config must be an object");
            return out;
        }
        bc = bcVal.toObject();
        for (const QString &optKey : {QStringLiteral("builder"), QStringLiteral("pack_path"),
                                      QStringLiteral("corpus"), QStringLiteral("categories"),
                                      QStringLiteral("pack_dir")}) {
            if (bc.contains(optKey) && !bc.value(optKey).isNull()) {
                const QJsonValue ov = bc.value(optKey);
                if (!ov.isString() || ov.toString().isEmpty()) {
                    out.manifestInvalid = true;
                    out.error = QStringLiteral("Invalid pack manifest build_config.%1").arg(optKey);
                    return out;
                }
            }
        }
        if (bc.contains(QStringLiteral("pack")) && !bc.value(QStringLiteral("pack")).isNull()
            && !bc.value(QStringLiteral("pack")).isObject()) {
            out.manifestInvalid = true;
            out.error = QStringLiteral("Invalid pack manifest build_config.pack");
            return out;
        }
        if (bc.contains(QStringLiteral("skills_dirs"))) {
            const QJsonValue sdv = bc.value(QStringLiteral("skills_dirs"));
            if (!sdv.isArray()) {
                out.manifestInvalid = true;
                out.error = QStringLiteral("Invalid pack manifest build_config.skills_dirs");
                return out;
            }
            const QJsonArray sda = sdv.toArray();
            for (const QJsonValue &sv : sda) {
                if (!sv.isString() || sv.toString().isEmpty()) {
                    out.manifestInvalid = true;
                    out.error = QStringLiteral("Invalid entry in build_config.skills_dirs");
                    return out;
                }
            }
        }
    }

    // UI F77 + F78: Validate pack_path verbatim even when inline pack exists, check agreement, and reject conflicting top-level fields.
    bool hasPathIdent = false;
    bool hasInlineIdent = false;
    PackConfigIdentity pathIdent;
    PackConfigIdentity inlineIdent;
    if (hasBuildConfig) {
        if (bc.contains(QStringLiteral("pack_path")) && !bc.value(QStringLiteral("pack_path")).isNull()) {
            const QString packPathRaw = bc.value(QStringLiteral("pack_path")).toString();
            QByteArray packBytes;
            if (!readSafeAbsolutePackJsonBytes(packPathRaw, &packBytes)) {
                out.manifestInvalid = true;
                out.error = QStringLiteral("Unreadable or unsafe build_config.pack_path");
                return out;
            }
            QJsonParseError perr;
            const QJsonDocument pdoc = QJsonDocument::fromJson(packBytes, &perr);
            if (perr.error != QJsonParseError::NoError || !pdoc.isObject()) {
                out.manifestInvalid = true;
                out.error = QStringLiteral("Malformed JSON in build_config.pack_path");
                return out;
            }
            QString pErr;
            if (!extractPackConfigIdentity(pdoc.object(), &pathIdent, &pErr)) {
                out.manifestInvalid = true;
                out.error = pErr;
                return out;
            }
            hasPathIdent = true;
        }
        if (bc.contains(QStringLiteral("pack")) && !bc.value(QStringLiteral("pack")).isNull()) {
            QString iErr;
            if (!extractPackConfigIdentity(bc.value(QStringLiteral("pack")).toObject(), &inlineIdent, &iErr)) {
                out.manifestInvalid = true;
                out.error = iErr;
                return out;
            }
            hasInlineIdent = true;
        }
        if (hasPathIdent && hasInlineIdent
            && (pathIdent.packId != inlineIdent.packId
                || pathIdent.skillName != inlineIdent.skillName
                || pathIdent.cliName != inlineIdent.cliName
                || pathIdent.envPrefix != inlineIdent.envPrefix
                || pathIdent.upstreamRepo != inlineIdent.upstreamRepo)) {
            out.manifestInvalid = true;
            out.error = QStringLiteral("Conflicting build_config.pack and build_config.pack_path identities");
            return out;
        }
    }

    QHash<QString, QString> topVals;
    for (const QString &key : {QStringLiteral("pack_id"), QStringLiteral("skill_name"),
                               QStringLiteral("cli_name"), QStringLiteral("env_prefix")}) {
        if (obj.contains(key)) {
            const QJsonValue v = obj.value(key);
            if (!v.isString()) {
                out.manifestInvalid = true;
                out.error = QStringLiteral("Pack manifest %1 must be a string").arg(key);
                return out;
            }
            const QString sv = v.toString();
            const bool valid = (key == QLatin1String("env_prefix"))
                ? isValidEnvPrefix(sv)
                : ((key == QLatin1String("pack_id")) ? isValidPackId(sv) : isValidSlug(sv));
            if (!valid) {
                out.manifestInvalid = true;
                out.error = QStringLiteral("Pack manifest %1 invalid").arg(key);
                return out;
            }
            topVals.insert(key, sv);
        }
    }

    out.hasPackConfig = (hasPathIdent || hasInlineIdent);
    out.packDir = hasBuildConfig ? bc.value(QStringLiteral("pack_dir")).toString() : QString();
    if (hasPathIdent || hasInlineIdent) {
        const PackConfigIdentity &cfgIdent = hasPathIdent ? pathIdent : inlineIdent;
        if ((topVals.contains(QStringLiteral("pack_id")) && topVals.value(QStringLiteral("pack_id")) != cfgIdent.packId)
            || (topVals.contains(QStringLiteral("skill_name")) && topVals.value(QStringLiteral("skill_name")) != cfgIdent.skillName)
            || (topVals.contains(QStringLiteral("cli_name")) && topVals.value(QStringLiteral("cli_name")) != cfgIdent.cliName)
            || (topVals.contains(QStringLiteral("env_prefix")) && topVals.value(QStringLiteral("env_prefix")) != cfgIdent.envPrefix)) {
            out.manifestInvalid = true;
            out.error = QStringLiteral("Conflicting top-level and build_config manifest identities");
            return out;
        }
        out.packId = cfgIdent.packId;
        out.skillName = cfgIdent.skillName;
        out.cliName = cfgIdent.cliName;
        out.envPrefix = cfgIdent.envPrefix;
        out.upstreamRepo = cfgIdent.upstreamRepo;
    } else {
        out.packId = topVals.value(QStringLiteral("pack_id"));
        out.skillName = topVals.value(QStringLiteral("skill_name"));
        out.cliName = topVals.value(QStringLiteral("cli_name"));
        out.envPrefix = topVals.value(QStringLiteral("env_prefix"));
        if (out.envPrefix.isEmpty() && !out.cliName.isEmpty())
            out.envPrefix = deriveEnvPrefix(out.cliName);
    }
    return out;
}

void stripGitOverrideEnv(QProcessEnvironment &env) {
    for (const QString &k : {
             QStringLiteral("GIT_DIR"),
             QStringLiteral("GIT_WORK_TREE"),
             QStringLiteral("GIT_COMMON_DIR"),
             QStringLiteral("GIT_INDEX_FILE"),
             QStringLiteral("GIT_OBJECT_DIRECTORY"),
             QStringLiteral("GIT_ALTERNATE_OBJECT_DIRECTORIES"),
             QStringLiteral("GIT_CEILING_DIRECTORIES"),
             QStringLiteral("GIT_DISCOVERY_ACROSS_FILESYSTEM"),
             QStringLiteral("GIT_NAMESPACE"),
             QStringLiteral("GIT_SUPER_PREFIX"),
             QStringLiteral("GIT_CONFIG"),
             QStringLiteral("GIT_CONFIG_GLOBAL"),
             QStringLiteral("GIT_CONFIG_SYSTEM"),
             QStringLiteral("GIT_CONFIG_NOSYSTEM"),
             QStringLiteral("GIT_CONFIG_PARAMETERS"),
             QStringLiteral("GIT_CONFIG_COUNT"),
             QStringLiteral("GIT_PREFIX"),
         }) {
        env.remove(k);
    }
    const QStringList allKeys = env.keys();
    for (const QString &k : allKeys) {
        if (k.startsWith(QStringLiteral("GIT_CONFIG_KEY_"))
            || k.startsWith(QStringLiteral("GIT_CONFIG_VALUE_"))) {
            env.remove(k);
        }
    }
}

QString resolveCanonicalPackRoot(const QString &packRoot, const QString &cliPath) {
    if (!packRoot.trimmed().isEmpty())
        return QFileInfo(packRoot.trimmed()).canonicalFilePath();
    if (!cliPath.trimmed().isEmpty()) {
        const QString canonCli = QFileInfo(cliPath.trimmed()).canonicalFilePath();
        if (!canonCli.isEmpty()) {
            const QFileInfo scriptsDir(QFileInfo(canonCli).path());
            if (scriptsDir.fileName() == QStringLiteral("scripts")) {
                const QString canonSkill = QFileInfo(scriptsDir.path()).canonicalFilePath();
                if (!canonSkill.isEmpty())
                    return findPackRoot(canonSkill);
            }
        }
    }
    return {};
}

QString detectGitTopDir(const QString &startDir, bool allowAncestorWalk = false, bool *timedOutOut = nullptr,
                          bool requireGit = false) {
    if (timedOutOut)
        *timedOutOut = false;
    QFileInfo fi(startDir);
    if (!fi.exists() || !fi.isDir())
        return {};
    const QString canonStart = fi.canonicalFilePath();
    if (canonStart.isEmpty())
        return {};
    if (t_forceGitTopDirTimeout) {
        if (timedOutOut)
            *timedOutOut = true;
        return {};
    }
    QProcess gitProc;
    QProcessEnvironment env = QProcessEnvironment::systemEnvironment();
    stripGitOverrideEnv(env);
    gitProc.setProcessEnvironment(env);
    gitProc.start(QStringLiteral("git"), {QStringLiteral("-C"), canonStart, QStringLiteral("rev-parse"), QStringLiteral("--show-toplevel")});
    const bool finished = gitProc.waitForFinished(5000);
    if (!finished) {
        gitProc.kill();
        gitProc.waitForFinished(1000);
        if (timedOutOut)
            *timedOutOut = true;
        return {};
    }
    if (gitProc.exitStatus() == QProcess::NormalExit && gitProc.exitCode() == 0) {
        const QString top = QString::fromUtf8(gitProc.readAllStandardOutput()).trimmed();
        if (!top.isEmpty()) {
            const QFileInfo topFi(top);
            if (topFi.exists() && topFi.isDir())
                return topFi.canonicalFilePath();
        }
    }
    if (requireGit)
        return {};
    if (!allowAncestorWalk) {
        if (QFileInfo::exists(QDir(canonStart).absoluteFilePath(QStringLiteral(".git"))))
            return canonStart;
        return {};
    }
    QDir dir(canonStart);
    while (true) {
        if (QFileInfo::exists(dir.absoluteFilePath(QStringLiteral(".git"))))
            return dir.canonicalPath();
        if (!dir.cdUp())
            break;
    }
    return {};
}

bool dirOrAncestorHasGitMarker(const QString &startDir) {
    QFileInfo fi(startDir);
    if (!fi.exists() || !fi.isDir())
        return false;
    const QString canonStart = fi.canonicalFilePath();
    if (canonStart.isEmpty())
        return false;
    QDir dir(canonStart);
    while (true) {
        const QFileInfo gitFi(dir.absoluteFilePath(QStringLiteral(".git")));
        if (gitFi.exists() || gitFi.isSymLink())
            return true;
        if (!dir.cdUp())
            break;
    }
    return false;
}

QString detectSourceRepoDirForPack(const QString &packRoot, const QString &cliPath,
                                   bool *manifestInvalidOut = nullptr, bool *gitTimedOutOut = nullptr,
                                   bool *declaredPackDirUnresolvedOut = nullptr,
                                   bool allowPlainNonGitPackDir = false) {
    if (manifestInvalidOut)
        *manifestInvalidOut = false;
    if (gitTimedOutOut)
        *gitTimedOutOut = false;
    if (declaredPackDirUnresolvedOut)
        *declaredPackDirUnresolvedOut = false;
    const QString canonRoot = resolveCanonicalPackRoot(packRoot, cliPath);
    if (canonRoot.isEmpty())
        return {};
    const ManifestPackIdentity mf = readPackManifestIdentity(canonRoot);
    if (mf.manifestInvalid) {
        if (manifestInvalidOut)
            *manifestInvalidOut = true;
        return {};
    }
    if (mf.loaded && !mf.packDir.isEmpty()) {
        bool timedOut = false;
        const QString top = detectGitTopDir(mf.packDir, false, &timedOut, true);
        if (timedOut && gitTimedOutOut)
            *gitTimedOutOut = true;
        else if (top.isEmpty() && declaredPackDirUnresolvedOut
                 && (!allowPlainNonGitPackDir
                     || !QFileInfo(mf.packDir).isDir()
                     || dirOrAncestorHasGitMarker(mf.packDir))) {
            *declaredPackDirUnresolvedOut = true;
        }
        return top;
    }
    bool timedOut = false;
    const QString top = detectGitTopDir(canonRoot, false, &timedOut, true);
    if (timedOut && gitTimedOutOut)
        *gitTimedOutOut = true;
    else if (top.isEmpty() && dirOrAncestorHasGitMarker(canonRoot) && declaredPackDirUnresolvedOut)
        *declaredPackDirUnresolvedOut = true;
    return top;
}

QString findPackRepoDir(const QString &skillDir, bool *manifestInvalidOut = nullptr, bool *gitTimedOutOut = nullptr,
                        bool *declaredPackDirUnresolvedOut = nullptr, const QString &renderedRoot = {}) {
    if (manifestInvalidOut)
        *manifestInvalidOut = false;
    if (gitTimedOutOut)
        *gitTimedOutOut = false;
    if (declaredPackDirUnresolvedOut)
        *declaredPackDirUnresolvedOut = false;
    const QString canonSkill = QFileInfo(skillDir).canonicalFilePath();
    if (canonSkill.isEmpty())
        return {};

    // Core F31 + UI G10 + F160: prefer identified rendered pack root before falling back to findPackRoot(skillDir).
    QString canonRoot;
    if (!renderedRoot.isEmpty()) {
        canonRoot = QFileInfo(renderedRoot).canonicalFilePath();
        if (canonRoot.isEmpty()) {
            if (manifestInvalidOut)
                *manifestInvalidOut = true;
            return {};
        }
    } else {
        canonRoot = findPackRoot(canonSkill);
    }
    if (!canonRoot.isEmpty()) {
        const ManifestPackIdentity mf = readPackManifestIdentity(canonRoot);
        if (!mf.loaded || mf.manifestInvalid) {
            if (manifestInvalidOut)
                *manifestInvalidOut = true;
            return {};
        }
        if (!mf.packDir.isEmpty()) {
            bool timedOut = false;
            const QString top = detectGitTopDir(mf.packDir, true, &timedOut, true);
            if (timedOut && gitTimedOutOut)
                *gitTimedOutOut = true;
            else if (top.isEmpty() && (!QFileInfo(mf.packDir).isDir() || dirOrAncestorHasGitMarker(mf.packDir))
                     && declaredPackDirUnresolvedOut) {
                *declaredPackDirUnresolvedOut = true;
            }
            return top;
        }
        bool timedOut = false;
        const QString top = detectGitTopDir(canonRoot, true, &timedOut, true);
        if (timedOut && gitTimedOutOut)
            *gitTimedOutOut = true;
        else if (top.isEmpty() && dirOrAncestorHasGitMarker(canonRoot) && declaredPackDirUnresolvedOut)
            *declaredPackDirUnresolvedOut = true;
        return top;
    }

    // UI F52: fallback for plain non-rendered skills walks full ancestor parent chain (matching wt-core).
    bool timedOut = false;
    const QString top = detectGitTopDir(canonSkill, true, &timedOut, true);
    if (timedOut && gitTimedOutOut)
        *gitTimedOutOut = true;
    else if (top.isEmpty() && dirOrAncestorHasGitMarker(canonSkill) && declaredPackDirUnresolvedOut)
        *declaredPackDirUnresolvedOut = true;
    return top;
}

bool verifyRegisteredCliPath(const QString &cliPath, const QString &packRoot, const QString &upstreamDb,
                             const QString &metaSkillName, const QString &metaCliName,
                             QString *recoveredPackRootOut, QString *errOut,
                             const QHash<QString, QString> *preloadedUpMeta = nullptr,
                             const QString &expectedPackId = {}) {
    if (cliPath.isEmpty()) {
        if (errOut)
            *errOut = QStringLiteral("CLI binary is not configured");
        return false;
    }
    if (!QFileInfo(cliPath).isAbsolute()) {
        if (errOut)
            *errOut = QStringLiteral("Refusing relative CLI path: %1").arg(cliPath);
        return false;
    }
    const QFileInfo cliFi(cliPath);
    if (!cliFi.exists() || !cliFi.isFile() || !cliFi.isExecutable()) {
        if (errOut)
            *errOut = QStringLiteral("Missing or non-executable CLI: %1").arg(cliPath);
        return false;
    }
    const QString canonCli = cliFi.canonicalFilePath();
    if (canonCli.isEmpty()) {
        if (errOut)
            *errOut = QStringLiteral("Cannot resolve CLI path: %1").arg(cliPath);
        return false;
    }
    const QString cliFileName = QFileInfo(canonCli).fileName();
    const QFileInfo scriptsDir(QFileInfo(canonCli).path());
    if (scriptsDir.fileName() != QStringLiteral("scripts")) {
        if (errOut)
            *errOut = QStringLiteral("Refusing CLI outside <pack_root>/<skill>/scripts/: %1").arg(cliPath);
        return false;
    }
    const QString canonSkill = QFileInfo(scriptsDir.path()).canonicalFilePath();
    const QString skillDirName = QFileInfo(canonSkill).fileName();
    const QString derivedRoot = findPackRoot(canonSkill);
    if (derivedRoot.isEmpty()) {
        if (errOut)
            *errOut = QStringLiteral("Verified pack_root (.skillpack-manifest.json + install.sh) not found for CLI %1").arg(cliPath);
        return false;
    }
    if (!isValidSlug(cliFileName)) {
        if (errOut)
            *errOut = QStringLiteral("Invalid CLI executable filename: %1").arg(cliFileName);
        return false;
    }
    if (!packRoot.isEmpty()) {
        if (!isValidPackRootDir(packRoot)) {
            if (errOut)
                *errOut = QStringLiteral("Pack pack_root is invalid: %1").arg(packRoot);
            return false;
        }
        const QString canonPackRoot = QFileInfo(packRoot).canonicalFilePath();
        if (derivedRoot != canonPackRoot) {
            if (errOut)
                *errOut = QStringLiteral("CLI %1 does not belong to pack_root %2").arg(cliPath, packRoot);
            return false;
        }
    }
    if (!metaSkillName.isEmpty() && skillDirName != metaSkillName) {
        if (errOut)
            *errOut = QStringLiteral("CLI skill folder '%1' does not match pack skill '%2'").arg(skillDirName, metaSkillName);
        return false;
    }
    if (!metaCliName.isEmpty() && cliFileName != metaCliName) {
        if (errOut)
            *errOut = QStringLiteral("CLI executable '%1' does not match meta cli_name '%2'").arg(cliFileName, metaCliName);
        return false;
    }

    const ManifestPackIdentity mf = readPackManifestIdentity(derivedRoot);
    if (!mf.loaded || mf.manifestInvalid) {
        if (errOut)
            *errOut = mf.error.isEmpty() ? QStringLiteral("Pack manifest unreadable or invalid") : mf.error;
        return false;
    }
    if (mf.packId.isEmpty() || !isValidPackId(mf.packId)) {
        if (errOut)
            *errOut = QStringLiteral("Pack manifest missing or invalid pack_id");
        return false;
    }
    if (!expectedPackId.isEmpty() && mf.packId != expectedPackId) {
        if (errOut)
            *errOut = QStringLiteral("Pack manifest pack_id '%1' does not match registered pack_id '%2'")
                          .arg(mf.packId, expectedPackId);
        return false;
    }
    if (!mf.skillName.isEmpty() && skillDirName != mf.skillName) {
        if (errOut)
            *errOut = QStringLiteral("CLI skill folder '%1' does not match manifest skill_name '%2'").arg(skillDirName, mf.skillName);
        return false;
    }
    if (!mf.cliName.isEmpty() && cliFileName != mf.cliName) {
        if (errOut)
            *errOut = QStringLiteral("CLI executable '%1' does not match manifest cli_name '%2'").arg(cliFileName, mf.cliName);
        return false;
    }

    QString effectiveEnvPrefix = mf.envPrefix;
    const QString expectedUp = canonSkill + QStringLiteral("/data/upstream.db");
    const bool upExists = !upstreamDb.isEmpty() && QFileInfo::exists(upstreamDb);
    if (upExists) {
        const QHash<QString, QString> upMeta = preloadedUpMeta ? *preloadedUpMeta : readUpstreamMeta(upstreamDb);
        const QString upPid = upMeta.value(QStringLiteral("pack_id"));
        const QString upSkill = upMeta.value(QStringLiteral("skill_name"));
        const QString upCli = upMeta.value(QStringLiteral("cli_name"));
        if (upPid.isEmpty() || !isValidPackId(upPid)) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db meta missing or invalid pack_id for CLI verification");
            return false;
        }
        if (upPid != mf.packId) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db pack_id '%1' does not match manifest pack_id '%2'").arg(upPid, mf.packId);
            return false;
        }
        if (upSkill.isEmpty() || upCli.isEmpty() || !isValidSlug(upSkill) || !isValidSlug(upCli)) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db meta missing or invalid skill_name or cli_name for CLI verification");
            return false;
        }
        if (skillDirName != upSkill) {
            if (errOut)
                *errOut = QStringLiteral("CLI skill folder '%1' does not match upstream skill_name '%2'").arg(skillDirName, upSkill);
            return false;
        }
        if (cliFileName != upCli) {
            if (errOut)
                *errOut = QStringLiteral("CLI executable '%1' does not match upstream cli_name '%2'").arg(cliFileName, upCli);
            return false;
        }
        const QString upEnvPfx = upMeta.value(QStringLiteral("env_prefix")).trimmed();
        if (isValidEnvPrefix(upEnvPfx))
            effectiveEnvPrefix = upEnvPfx;
    } else {
        // UI F34: Never skip executable ownership validation when upstream.db is absent.
        const QString resolvedSkill = !metaSkillName.isEmpty() ? metaSkillName : mf.skillName;
        const QString resolvedCli = !metaCliName.isEmpty() ? metaCliName : mf.cliName;
        if (resolvedSkill.isEmpty() || resolvedCli.isEmpty()) {
            if (errOut)
                *errOut = QStringLiteral("Cannot verify executable identity when upstream.db is absent and manifest lacks skill_name/cli_name");
            return false;
        }
    }

    if (!isValidEnvPrefix(effectiveEnvPrefix))
        effectiveEnvPrefix = deriveEnvPrefix(cliFileName);

    if (!upstreamDb.isEmpty()) {
        const QString resolvedUp = upExists ? QFileInfo(upstreamDb).canonicalFilePath() : absoluteNormalizedPath(upstreamDb);
        if (resolvedUp.isEmpty()) {
            if (errOut)
                *errOut = QStringLiteral("Cannot resolve upstream.db path: %1").arg(upstreamDb);
            return false;
        }
        if (resolvedUp != expectedUp) {
            QStringList allowedEnvVars = {QStringLiteral("OPINIONATED_UPSTREAM_DB"), QStringLiteral("TDOS_UPSTREAM_DB")};
            if (isValidEnvPrefix(effectiveEnvPrefix))
                allowedEnvVars << (effectiveEnvPrefix + QStringLiteral("_UPSTREAM_DB"));
            bool matchesEnvOverride = false;
            for (const QString &varName : allowedEnvVars) {
                const QString envVal = qEnvironmentVariable(varName.toUtf8().constData());
                if (!envVal.isEmpty() && sameFileOrPath(upstreamDb, envVal)) {
                    matchesEnvOverride = true;
                    break;
                }
            }
            if (!matchesEnvOverride) {
                if (errOut)
                    *errOut = QStringLiteral("CLI %1 requires exact upstream.db %2 (got %3)").arg(cliPath, expectedUp, upstreamDb);
                return false;
            }
        }
    }
    if (recoveredPackRootOut)
        *recoveredPackRootOut = derivedRoot;
    return true;
}

QSet<QString> tableColumnSet(QSqlDatabase &db, const QString &tableName, bool *okOut) {
    QSet<QString> cols;
    QSqlQuery q(db);
    if (!q.exec(QStringLiteral("PRAGMA table_info(\"%1\")").arg(tableName))) {
        if (okOut)
            *okOut = false;
        return cols;
    }
    while (q.next())
        cols.insert(q.value(1).toString());
    if (okOut)
        *okOut = true;
    return cols;
}

bool isValidUtf8Bytes(const QByteArray &bytes) {
    const auto *data = reinterpret_cast<const unsigned char *>(bytes.constData());
    const qsizetype n = bytes.size();
    qsizetype i = 0;
    while (i < n) {
        const unsigned char b0 = data[i];
        if (b0 <= 0x7Fu) {
            i += 1;
            continue;
        }
        if (b0 >= 0xC2u && b0 <= 0xDFu) {
            if (i + 1 >= n || (data[i + 1] & 0xC0u) != 0x80u)
                return false;
            i += 2;
            continue;
        }
        if (b0 >= 0xE0u && b0 <= 0xEFu) {
            if (i + 2 >= n)
                return false;
            const unsigned char b1 = data[i + 1];
            const unsigned char b2 = data[i + 2];
            if ((b1 & 0xC0u) != 0x80u || (b2 & 0xC0u) != 0x80u)
                return false;
            if (b0 == 0xE0u && b1 < 0xA0u)
                return false;
            if (b0 == 0xEDu && b1 > 0x9Fu)
                return false;
            i += 3;
            continue;
        }
        if (b0 >= 0xF0u && b0 <= 0xF4u) {
            if (i + 3 >= n)
                return false;
            const unsigned char b1 = data[i + 1];
            const unsigned char b2 = data[i + 2];
            const unsigned char b3 = data[i + 3];
            if ((b1 & 0xC0u) != 0x80u || (b2 & 0xC0u) != 0x80u || (b3 & 0xC0u) != 0x80u)
                return false;
            if (b0 == 0xF0u && b1 < 0x90u)
                return false;
            if (b0 == 0xF4u && b1 > 0x8Fu)
                return false;
            i += 4;
            continue;
        }
        return false;
    }
    return true;
}

bool isForbiddenHostLabelChar(uint cp) {
    if (cp < 0x80u)
        return !((cp >= '0' && cp <= '9') || (cp >= 'A' && cp <= 'Z') || (cp >= 'a' && cp <= 'z') || cp == '-');
    const QChar::UnicodeVersion uv = QChar::unicodeVersion(cp);
    if (uv == QChar::Unicode_Unassigned || uv > QChar::Unicode_14_0)
        return true;
    switch (QChar::category(cp)) {
    case QChar::Other_Control:
    case QChar::Other_Format:
    case QChar::Other_PrivateUse:
    case QChar::Other_Surrogate:
    case QChar::Other_NotAssigned:
    case QChar::Separator_Space:
    case QChar::Separator_Line:
    case QChar::Separator_Paragraph:
        return true;
    default:
        break;
    }
    if ((cp >= 0xFE00u && cp <= 0xFE0Fu)
        || (cp >= 0xE0100u && cp <= 0xE01EFu)
        || (cp >= 0x180Bu && cp <= 0x180Fu)
        || (cp >= 0x2FF0u && cp <= 0x2FFFu)
        || (cp >= 0xFDD0u && cp <= 0xFDEFu)
        || (cp & 0xFFFEu) == 0xFFFEu
        || (cp >= 0x105C0u && cp <= 0x105FFu)
        || (cp >= 0x11080u && cp <= 0x110CFu)
        || (cp >= 0x11100u && cp <= 0x1114Fu)
        || (cp >= 0x11300u && cp <= 0x113FFu)
        || (cp >= 0x11480u && cp <= 0x114DFu)
        || (cp >= 0x11580u && cp <= 0x115FFu)
        || (cp >= 0x11900u && cp <= 0x1195Fu)
        || (cp >= 0x16100u && cp <= 0x1613Fu)
        || (cp >= 0x16D40u && cp <= 0x16D7Fu)
        || (cp >= 0x1D100u && cp <= 0x1D1FFu)) {
        return true;
    }
    return cp == 0x034Fu || cp == 0x115Fu || cp == 0x1160u || cp == 0x17B4u
        || cp == 0x17B5u || cp == 0x1806u || cp == 0x3002u || cp == 0x3164u
        || cp == 0x31EFu || cp == 0xFF0Eu || cp == 0xFF61u || cp == 0xFFA0u
        || cp == 0xFFFCu || cp == 0xFFFDu;
}

bool isMarkCodePoint(uint cp) {
    const QChar::Category c = QChar::category(cp);
    return c == QChar::Mark_NonSpacing || c == QChar::Mark_SpacingCombining || c == QChar::Mark_Enclosing;
}

bool isValidHostLabelBidi(const QList<uint> &ucs4) {
    auto bidiDir = [](uint cp) -> QChar::Direction {
        // U+1171E changed from NSM (Unicode 14.0-15.1) to L (Unicode 16.0+).
        return (cp == 0x1171Eu) ? QChar::DirL : QChar::direction(cp);
    };
    bool hasBidiTrigger = false;
    for (const uint cp : ucs4) {
        const QChar::Direction d = bidiDir(cp);
        if (d == QChar::DirR || d == QChar::DirAL || d == QChar::DirAN) {
            hasBidiTrigger = true;
            break;
        }
    }
    if (!hasBidiTrigger)
        return true;
    const QChar::Direction firstDir = bidiDir(ucs4.first());
    if (firstDir != QChar::DirR && firstDir != QChar::DirAL)
        return false;
    bool hasEN = false;
    bool hasAN = false;
    for (const uint cp : ucs4) {
        const QChar::Direction d = bidiDir(cp);
        switch (d) {
        case QChar::DirR:
        case QChar::DirAL:
        case QChar::DirES:
        case QChar::DirCS:
        case QChar::DirET:
        case QChar::DirON:
        case QChar::DirBN:
        case QChar::DirNSM:
            break;
        case QChar::DirEN:
            hasEN = true;
            break;
        case QChar::DirAN:
            hasAN = true;
            break;
        default:
            return false;
        }
    }
    if (hasEN && hasAN)
        return false;
    const QChar::Direction lastDir = bidiDir(ucs4.last());
    return lastDir == QChar::DirR || lastDir == QChar::DirAL;
}

QString sanitizeStrictHost(const QString &host) {
    if (host.isEmpty())
        return {};
    if (host.contains(QLatin1Char(':'))) {
        const QString candidate = (host.startsWith(QLatin1Char('[')) && host.endsWith(QLatin1Char(']')))
            ? host.mid(1, host.size() - 2)
            : host;
        if (candidate.contains(QLatin1Char('%')))
            return {};
        const QHostAddress addr(candidate);
        if (addr.protocol() != QAbstractSocket::IPv6Protocol)
            return {};
        return QLatin1Char('[') + candidate + QLatin1Char(']');
    }
    const bool trailingDot = host.endsWith(QLatin1Char('.')) && host.size() > 1;
    const QString core = trailingDot ? host.left(host.size() - 1) : host;
    if (core.isEmpty() || core.contains(QStringLiteral(".."))
        || core.startsWith(QLatin1Char('.')) || core.endsWith(QLatin1Char('.'))) {
        return {};
    }
    bool hostHasNonAscii = false;
    for (const QChar ch : core) {
        if (ch.unicode() >= 0x80) {
            hostHasNonAscii = true;
            break;
        }
    }
    const QStringList rawLbls = core.split(QLatin1Char('.'), Qt::KeepEmptyParts);
    for (const QString &rawLbl : rawLbls) {
        if (rawLbl.isEmpty() || rawLbl.startsWith(QLatin1Char('-')) || rawLbl.endsWith(QLatin1Char('-')))
            return {};
        for (const uint cp : rawLbl.toUcs4()) {
            if (isForbiddenHostLabelChar(cp))
                return {};
        }
        const QString normLbl = rawLbl.normalized(QString::NormalizationForm_KC);
        const QList<uint> ucs4 = normLbl.toUcs4();
        if (ucs4.isEmpty()
            || normLbl.startsWith(QLatin1Char('-')) || normLbl.endsWith(QLatin1Char('-'))
            || normLbl.contains(QLatin1Char('.'))
            || isMarkCodePoint(ucs4.first())) {
            return {};
        }
        for (const uint cp : ucs4) {
            if (isForbiddenHostLabelChar(cp))
                return {};
        }
        if (!isValidHostLabelBidi(ucs4))
            return {};
    }
    const QByteArray ace = QUrl::toAce(core);
    if (ace.isEmpty())
        return {};
    const QString asciiCore = QString::fromLatin1(ace);
    if (asciiCore.size() > 253)
        return {};
    const QStringList asciiLbls = asciiCore.split(QLatin1Char('.'), Qt::KeepEmptyParts);
    if (asciiLbls.size() != rawLbls.size())
        return {};
    static const QRegularExpression labelRe(QStringLiteral("\\A[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\\z"));
    for (int i = 0; i < asciiLbls.size(); ++i) {
        const QString &albl = asciiLbls.at(i);
        if (!labelRe.match(albl).hasMatch())
            return {};
        const bool isXn = albl.startsWith(QLatin1String("xn--"), Qt::CaseInsensitive);
        if (hostHasNonAscii || isXn) {
            const QString lowerAlbl = albl.toLower();
            const QString mappedLbl = isXn
                ? QUrl::fromAce(lowerAlbl.toLatin1(), QUrl::IgnoreIDNWhitelist)
                : albl;
            if (mappedLbl.isEmpty() || mappedLbl.startsWith(QLatin1Char('-')) || mappedLbl.endsWith(QLatin1Char('-')))
                return {};
            if (isXn) {
                if (mappedLbl.startsWith(QLatin1String("xn--"), Qt::CaseInsensitive))
                    return {};
                bool hasNonAscii = false;
                for (const QChar ch : mappedLbl) {
                    if (ch.unicode() >= 0x80) {
                        hasNonAscii = true;
                        break;
                    }
                }
                if (!hasNonAscii)
                    return {};
                const QByteArray reAce = QUrl::toAce(mappedLbl);
                if (reAce.isEmpty() || QString::fromLatin1(reAce).compare(lowerAlbl, Qt::CaseInsensitive) != 0)
                    return {};
            }
            const QList<uint> mappedUcs4 = mappedLbl.toUcs4();
            if (mappedUcs4.isEmpty() || isMarkCodePoint(mappedUcs4.first()))
                return {};
            for (const uint cp : mappedUcs4) {
                if (isForbiddenHostLabelChar(cp))
                    return {};
            }
            if (!isValidHostLabelBidi(mappedUcs4))
                return {};
            if (mappedLbl.size() >= 4 && mappedLbl.mid(2, 2) == QStringLiteral("--"))
                return {};
        }
    }
    return host;
}

QString decodeCredSyntaxOnly(const QString &text) {
    if (!text.contains(QLatin1Char('%')))
        return text;
    static const QRegularExpression dsRe(QStringLiteral("(?::|%(?:25)*3[Aa])(?:/|%(?:25)*2[Ff])(?:/|%(?:25)*2[Ff])"));
    static const QRegularExpression slash2Re(QStringLiteral("(?:/|%(?:25)*2[Ff])(?:/|%(?:25)*2[Ff])"));
    static const QRegularExpression colRe(QStringLiteral("%(?:25)*3[Aa]"));
    static const QRegularExpression atRe(QStringLiteral("%(?:25)*40"));
    QString out = text;
    for (int round = 0; round < 16; ++round) {
        QString nxt;
        nxt.reserve(out.size());
        bool changed = false;
        for (int i = 0; i < out.size(); ++i) {
            if (out.at(i) == QLatin1Char('%') && i + 2 < out.size()) {
                const ushort c1 = out.at(i + 1).unicode();
                const ushort c2 = out.at(i + 2).unicode();
                char decoded = 0;
                if (c1 == '2' && c2 == '5')
                    decoded = '%';
                else if (c1 == '3' && c2 >= '0' && c2 <= '9')
                    decoded = static_cast<char>('0' + (c2 - '0'));
                else if (c1 == '4' && c2 >= '1' && c2 <= '6')
                    decoded = static_cast<char>('A' + (c2 - '1'));
                else if (c1 == '6' && c2 >= '1' && c2 <= '6')
                    decoded = static_cast<char>('a' + (c2 - '1'));
                if (decoded != 0) {
                    nxt.append(QLatin1Char(decoded));
                    i += 2;
                    changed = true;
                    continue;
                }
            }
            nxt.append(out.at(i));
        }
        if (!changed)
            break;
        out = std::move(nxt);
    }
    out.replace(dsRe, QStringLiteral("://"));
    out.replace(slash2Re, QStringLiteral("//"));
    out.replace(colRe, QStringLiteral(":"));
    out.replace(atRe, QStringLiteral("@"));
    return out;
}

QString unquotePercentOnce(const QString &s) {
    if (!s.contains(QLatin1Char('%')))
        return s;
    const QByteArray utf8 = s.toUtf8();
    QByteArray out;
    out.reserve(utf8.size());
    auto hexDigit = [](char ch) -> int {
        if (ch >= '0' && ch <= '9') return ch - '0';
        if (ch >= 'a' && ch <= 'f') return ch - 'a' + 10;
        if (ch >= 'A' && ch <= 'F') return ch - 'A' + 10;
        return -1;
    };
    for (int i = 0; i < utf8.size(); ++i) {
        if (utf8.at(i) == '%' && i + 2 < utf8.size()) {
            const int hi = hexDigit(utf8.at(i + 1));
            const int lo = hexDigit(utf8.at(i + 2));
            if (hi >= 0 && lo >= 0) {
                out.append(static_cast<char>((hi << 4) | lo));
                i += 2;
                continue;
            }
        }
        out.append(utf8.at(i));
    }
    return QString::fromUtf8(out);
}

QStringList urlPercentDecodeVariants(const QString &text, int maxRounds = 16) {
    QStringList variants;
    variants << text;
    QString cur = text;
    for (int r = 0; r < maxRounds; ++r) {
        const QString nxt = unquotePercentOnce(cur);
        if (nxt == cur)
            break;
        variants << nxt;
        cur = nxt;
    }
    return variants;
}

struct SplitUrlParts {
    QString scheme;
    QString netloc;
    QString rawHostname;
    QString hostname;
    int port = -1;
    bool hasUsernameOrPassword = false;
    QString path;
    QString query;
    QString fragment;
};

bool splitRawUrl(const QString &raw, SplitUrlParts *out) {
    SplitUrlParts p;
    QString afterScheme;
    if (raw.startsWith(QStringLiteral("//"))) {
        afterScheme = raw;
    } else {
        static const QRegularExpression schemeRe(QStringLiteral("\\A([A-Za-z][A-Za-z0-9+.-]*)://"));
        const QRegularExpressionMatch sm = schemeRe.match(raw);
        if (!sm.hasMatch())
            return false;
        p.scheme = sm.captured(1).toLower();
        afterScheme = raw.mid(p.scheme.size() + 1);
    }
    if (!afterScheme.startsWith(QStringLiteral("//")))
        return false;
    const QString rest = afterScheme.mid(2);
    int netlocEnd = rest.size();
    for (int i = 0; i < rest.size(); ++i) {
        const QChar c = rest.at(i);
        if (c == QLatin1Char('/') || c == QLatin1Char('?') || c == QLatin1Char('#')) {
            netlocEnd = i;
            break;
        }
    }
    p.netloc = rest.left(netlocEnd);
    const QString tail = rest.mid(netlocEnd);
    const int hashIdx = tail.indexOf(QLatin1Char('#'));
    const QString beforeFrag = (hashIdx >= 0) ? tail.left(hashIdx) : tail;
    p.fragment = (hashIdx >= 0) ? tail.mid(hashIdx + 1) : QString{};
    const int qIdx = beforeFrag.indexOf(QLatin1Char('?'));
    p.path = (qIdx >= 0) ? beforeFrag.left(qIdx) : beforeFrag;
    p.query = (qIdx >= 0) ? beforeFrag.mid(qIdx + 1) : QString{};

    const int atIdx = p.netloc.lastIndexOf(QLatin1Char('@'));
    QString hostPort;
    if (atIdx >= 0) {
        const QString userInfo = p.netloc.left(atIdx);
        hostPort = p.netloc.mid(atIdx + 1);
        const int uColon = userInfo.indexOf(QLatin1Char(':'));
        const QString u = (uColon >= 0) ? userInfo.left(uColon) : userInfo;
        const QString pw = (uColon >= 0) ? userInfo.mid(uColon + 1) : QString{};
        p.hasUsernameOrPassword = !u.isEmpty() || !pw.isEmpty();
    } else {
        hostPort = p.netloc;
    }

    auto parsePortStr = [](const QString &pstr, int *portOut) -> bool {
        if (pstr.isEmpty()) {
            *portOut = -1;
            return true;
        }
        for (const QChar ch : pstr) {
            if (ch < QLatin1Char('0') || ch > QLatin1Char('9'))
                return false;
        }
        bool ok = false;
        const int pv = pstr.toInt(&ok);
        if (!ok || pv < 0 || pv > 65535)
            return false;
        *portOut = pv;
        return true;
    };

    if (hostPort.startsWith(QLatin1Char('['))) {
        const int closeIdx = hostPort.indexOf(QLatin1Char(']'));
        if (closeIdx < 0)
            return false;
        const QString candidate = hostPort.mid(1, closeIdx - 1);
        if (candidate.contains(QLatin1Char('[')) || candidate.contains(QLatin1Char('%')))
            return false;
        const QHostAddress addr(candidate);
        if (addr.protocol() != QAbstractSocket::IPv6Protocol)
            return false;
        p.rawHostname = candidate;
        p.hostname = candidate.toLower();
        const QString after = hostPort.mid(closeIdx + 1);
        if (!after.isEmpty()) {
            if (!after.startsWith(QLatin1Char(':')))
                return false;
            if (!parsePortStr(after.mid(1), &p.port))
                return false;
        }
    } else {
        if (hostPort.contains(QLatin1Char('[')) || hostPort.contains(QLatin1Char(']')))
            return false;
        const int colonIdx = hostPort.indexOf(QLatin1Char(':'));
        if (colonIdx >= 0) {
            if (hostPort.indexOf(QLatin1Char(':'), colonIdx + 1) >= 0)
                return false;
            p.rawHostname = hostPort.left(colonIdx);
            p.hostname = p.rawHostname.toLower();
            if (!parsePortStr(hostPort.mid(colonIdx + 1), &p.port))
                return false;
        } else {
            p.rawHostname = hostPort;
            p.hostname = hostPort.toLower();
        }
    }

    if (out)
        *out = p;
    return true;
}

bool urlHasEmbeddedCreds(const QString &part, bool isPath) {
    if (isPath && (part.contains(QStringLiteral("://")) || part.contains(QStringLiteral("//"))))
        return true;
    if (!part.contains(QLatin1Char('@')) && !part.contains(QStringLiteral("//")))
        return false;
    auto isHostStop = [](QChar c) {
        return c == QLatin1Char('/') || c == QLatin1Char('?') || c == QLatin1Char('#')
            || c == QLatin1Char('&') || c == QLatin1Char(';') || c == QLatin1Char(',')
            || c == QLatin1Char(' ') || c == QLatin1Char('\t') || c == QLatin1Char('\r')
            || c == QLatin1Char('\n');
    };
    auto isBoundary = [](QChar c) {
        return c == QLatin1Char('/') || c == QLatin1Char('?') || c == QLatin1Char('#')
            || c == QLatin1Char(' ') || c == QLatin1Char('\t') || c == QLatin1Char('\r')
            || c == QLatin1Char('\n');
    };
    const int n = part.size();
    if (isPath) {
        int segStart = 0;
        int firstColon = -1;
        int lastSep = -1;
        for (int i = 0; i < n; ++i) {
            const QChar ch = part.at(i);
            if (isBoundary(ch)) {
                segStart = i + 1;
                firstColon = -1;
                lastSep = -1;
                continue;
            }
            if (ch == QLatin1Char(',') || ch == QLatin1Char(';')) {
                lastSep = i;
                continue;
            }
            if (ch == QLatin1Char(':') && firstColon < 0) {
                firstColon = i;
                continue;
            }
            if (ch == QLatin1Char('@') && i + 1 < n && !isHostStop(part.at(i + 1))) {
                if (segStart > 0 && lastSep >= segStart && i > lastSep + 1)
                    return true;
                if (firstColon >= segStart && firstColon < i - 1)
                    return true;
            }
        }
        return false;
    }
    int segStart = 0;
    int lastEq = -1;
    int firstColon = -1;
    int eqBeforeColon = -1;
    bool sawNonColonAfterColon = false;
    bool sawDslash = false;
    bool sawAtHost = false;
    for (int i = 0; i < n; ++i) {
        const QChar ch = part.at(i);
        if (ch == QLatin1Char('/') && i > 0 && part.at(i - 1) == QLatin1Char('/')) {
            sawDslash = true;
            if (sawAtHost)
                return true;
        }
        if (isBoundary(ch)) {
            segStart = i + 1;
            lastEq = -1;
            firstColon = -1;
            eqBeforeColon = -1;
            sawNonColonAfterColon = false;
            if (ch != QLatin1Char('/')) {
                sawDslash = false;
                sawAtHost = false;
            }
            continue;
        }
        if (ch == QLatin1Char('=')) {
            lastEq = i;
            if (firstColon >= 0)
                sawNonColonAfterColon = true;
            continue;
        }
        if (ch == QLatin1Char(':')) {
            if (firstColon < 0) {
                firstColon = i;
                eqBeforeColon = lastEq;
                sawNonColonAfterColon = false;
            }
            continue;
        }
        if (ch == QLatin1Char('@')) {
            if (i + 1 < n && !isHostStop(part.at(i + 1))) {
                if (sawDslash)
                    return true;
                sawAtHost = true;
                if (firstColon >= 0) {
                    const int userStart = (eqBeforeColon >= segStart) ? (eqBeforeColon + 1) : segStart;
                    if ((userStart < firstColon && firstColon < i - 1)
                        || (userStart == firstColon && firstColon < i - 1 && sawNonColonAfterColon)) {
                        return true;
                    }
                }
            }
            continue;
        }
        if (firstColon >= 0)
            sawNonColonAfterColon = true;
    }
    return false;
}

bool fragPieceSafeEnd(const QString &piece) {
    const QStringList pieceVariants = urlPercentDecodeVariants(piece);
    bool anyColon = false;
    for (const QString &v : pieceVariants) {
        if (v.contains(QLatin1Char(':'))) {
            anyColon = true;
            break;
        }
    }
    if (!anyColon)
        return true;
    const int eqIdx = piece.indexOf(QLatin1Char('='));
    if (eqIdx < 0)
        return false;
    const QString rawK = piece.left(eqIdx);
    const QString rawV = piece.mid(eqIdx + 1);
    static const QRegularExpression keyRe(QStringLiteral("\\A[A-Za-z0-9._-]+\\z"));
    if (!keyRe.match(rawK).hasMatch())
        return false;
    const QStringList valVariants = urlPercentDecodeVariants(rawV);
    for (const QString &v : valVariants) {
        if (v.contains(QLatin1Char('@')) || decodeCredSyntaxOnly(v).contains(QLatin1Char('@')))
            return false;
    }
    const QString &decV = valVariants.last();
    static const QRegularExpression numColonRe(QStringLiteral("\\A\\d+(?::\\d+)+\\z"));
    if (!decV.contains(QLatin1Char(':')) || numColonRe.match(decV).hasMatch())
        return true;
    static const QRegularExpression schemePrefixRe(QStringLiteral("\\A[A-Za-z][A-Za-z0-9+.-]*://"));
    static const QRegularExpression singleSlashRe(QStringLiteral("%2[Ff]"));
    static const QRegularExpression singleLbrackRe(QStringLiteral("%5[Bb]"));
    static const QRegularExpression singleRbrackRe(QStringLiteral("%5[Dd]"));
    QString credV = decodeCredSyntaxOnly(rawV);
    credV.replace(singleSlashRe, QStringLiteral("/"));
    credV.replace(singleLbrackRe, QStringLiteral("["));
    credV.replace(singleRbrackRe, QStringLiteral("]"));
    if (schemePrefixRe.match(credV).hasMatch() || credV.startsWith(QStringLiteral("//"))) {
        SplitUrlParts pc;
        if (!splitRawUrl(credV.contains(QStringLiteral("://")) ? credV : (QStringLiteral("https:") + credV), &pc))
            return false;
        if (pc.netloc.contains(QLatin1Char(':'))
            && (pc.netloc.contains(QLatin1Char('%')) || pc.hasUsernameOrPassword || pc.hostname.isEmpty())) {
            return false;
        }
    }
    bool sawUrlVariant = false;
    for (const QString &v : valVariants) {
        if (schemePrefixRe.match(v).hasMatch() || v.startsWith(QStringLiteral("//"))) {
            sawUrlVariant = true;
            SplitUrlParts p;
            if (!splitRawUrl(v.contains(QStringLiteral("://")) ? v : (QStringLiteral("https:") + v), &p))
                return false;
            if (p.hostname.isEmpty()
                || p.netloc.contains(QLatin1Char('%'))
                || p.hasUsernameOrPassword
                || p.path.contains(QLatin1Char(':'))
                || p.query.contains(QLatin1Char(':'))
                || p.fragment.contains(QLatin1Char(':'))
                || p.path.contains(QStringLiteral("%3a"), Qt::CaseInsensitive)
                || p.query.contains(QStringLiteral("%3a"), Qt::CaseInsensitive)
                || p.fragment.contains(QStringLiteral("%3a"), Qt::CaseInsensitive)) {
                return false;
            }
        }
    }
    return sawUrlVariant;
}

void pieceHasUnterminatedUrlAuthority(const QString &piece, bool *untermOut, bool *allFqdnOut) {
    static const QRegularExpression keyRe(QStringLiteral("\\A[A-Za-z0-9._-]+\\z"));
    static const QRegularExpression schemePrefixRe(QStringLiteral("\\A[A-Za-z][A-Za-z0-9+.-]*://"));
    static const QRegularExpression rawSchemePrefixRe(QStringLiteral(
        "\\A(?:[A-Za-z][A-Za-z0-9+.-]*(?::|%(?:25)*3[Aa]))?(?:/|%(?:25)*2[Ff])(?:/|%(?:25)*2[Ff])"));
    const int eqIdx = piece.indexOf(QLatin1Char('='));
    const QString rawVal = (eqIdx >= 0 && keyRe.match(piece.left(eqIdx)).hasMatch())
        ? piece.mid(eqIdx + 1)
        : piece;
    const QStringList srcVariants = urlPercentDecodeVariants(rawVal);
    bool rawHasLitDelim = false;
    const QRegularExpressionMatch rawM = rawSchemePrefixRe.match(rawVal);
    if (rawM.hasMatch()) {
        const QString tail = rawVal.mid(rawM.capturedEnd());
        rawHasLitDelim = tail.contains(QLatin1Char('/'))
            || tail.contains(QLatin1Char('?'))
            || tail.contains(QLatin1Char('#'));
    }
    bool unterm = false;
    bool allFqdn = true;
    for (const QString &cand : srcVariants) {
        if (!schemePrefixRe.match(cand).hasMatch() && !cand.startsWith(QStringLiteral("//")))
            continue;
        SplitUrlParts p;
        if (!splitRawUrl(cand.contains(QStringLiteral("://")) ? cand : (QStringLiteral("https:") + cand), &p)) {
            unterm = true;
            allFqdn = false;
            continue;
        }
        if (!p.hostname.isEmpty()) {
            const bool decodedUnterm = p.path.isEmpty() && p.query.isEmpty() && p.fragment.isEmpty();
            if (decodedUnterm || !rawHasLitDelim) {
                unterm = true;
                if (decodedUnterm && !p.hostname.contains(QLatin1Char('.')) && !p.hostname.contains(QLatin1Char(':')))
                    allFqdn = false;
            }
        }
    }
    *untermOut = unterm;
    *allFqdnOut = allFqdn;
}

QStringList splitRawKvParams(const QString &rawText) {
    const QStringList pieces = rawText.split(QLatin1Char('&'));
    const int n = pieces.size();
    if (n <= 1)
        return pieces;
    QVector<bool> sufAnyAt(n + 1, false);
    QVector<bool> sufNonEmailAt(n + 1, false);
    static const QRegularExpression afterAtRe(QStringLiteral("\\A[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\\z"));
    static const QRegularExpression nextParamRe(QStringLiteral("\\A[A-Za-z0-9._-]+="));
    for (int k = n - 1; k >= 0; --k) {
        bool hasAt = false;
        bool hasNonEmailAt = false;
        QStringList pvars;
        for (const QString &bv : urlPercentDecodeVariants(pieces.at(k))) {
            pvars.append(bv);
            const QString syn = decodeCredSyntaxOnly(bv);
            if (syn != bv)
                pvars.append(syn);
        }
        for (const QString &v : pvars) {
            const int atIdx = v.indexOf(QLatin1Char('@'));
            if (atIdx >= 0) {
                hasAt = true;
                const QString beforeAt = v.left(atIdx);
                const QString afterAt = v.mid(atIdx + 1);
                if (!beforeAt.contains(QLatin1Char('=')) || !afterAtRe.match(afterAt).hasMatch())
                    hasNonEmailAt = true;
            }
        }
        sufAnyAt[k] = hasAt || sufAnyAt[k + 1];
        sufNonEmailAt[k] = hasNonEmailAt || sufNonEmailAt[k + 1];
    }
    QStringList out;
    QStringList cur;
    cur << pieces.at(0);
    for (int idx = 1; idx < n; ++idx) {
        const QString &nxt = pieces.at(idx);
        bool canSplit = nextParamRe.match(nxt).hasMatch() && cur.size() == 1 && fragPieceSafeEnd(cur.at(0));
        if (canSplit) {
            bool unterm = false;
            bool hostIsFqdn = true;
            pieceHasUnterminatedUrlAuthority(cur.at(0), &unterm, &hostIsFqdn);
            if (unterm && (hostIsFqdn ? sufNonEmailAt[idx] : sufAnyAt[idx]))
                canSplit = false;
        }
        if (canSplit) {
            out << cur.at(0);
            cur.clear();
            cur << nxt;
        } else {
            cur << nxt;
        }
    }
    out << cur.join(QLatin1Char('&'));
    return out;
}

bool isValidProblemSourceUrl(const QString &url) {
    if (url.isEmpty() || url != url.trimmed())
        return false;
    for (const QChar ch : url) {
        if (ch.isSpace() || ch.unicode() < 0x20 || ch.unicode() == 0x7F)
            return false;
    }
    if (!url.startsWith(QStringLiteral("http://")) && !url.startsWith(QStringLiteral("https://")))
        return false;
    SplitUrlParts parsed;
    if (!splitRawUrl(url, &parsed))
        return false;
    if ((parsed.scheme != QStringLiteral("http") && parsed.scheme != QStringLiteral("https"))
        || parsed.hostname.isEmpty()
        || parsed.hasUsernameOrPassword
        || parsed.netloc.contains(QLatin1Char('@'))
        || parsed.netloc.contains(QLatin1Char('\\'))
        || parsed.netloc.contains(QLatin1Char('%'))
        || sanitizeStrictHost(parsed.rawHostname).isEmpty()) {
        return false;
    }
    for (const QString &pv : urlPercentDecodeVariants(parsed.path)) {
        if (urlHasEmbeddedCreds(pv, true))
            return false;
        const QString syn = decodeCredSyntaxOnly(pv);
        if (syn != pv && urlHasEmbeddedCreds(syn, true))
            return false;
    }
    static const QRegularExpression keyRe(QStringLiteral("\\A[A-Za-z0-9._-]+\\z"));
    auto checkKvSection = [&](const QString &section) -> bool {
        if (section.isEmpty())
            return true;
        const QStringList items = splitRawKvParams(section);
        for (const QString &rawItem : items) {
            if (rawItem.isEmpty())
                continue;
            QStringList cands;
            cands << rawItem;
            const int eqIdx = rawItem.indexOf(QLatin1Char('='));
            if (eqIdx >= 0) {
                const QString rk = rawItem.left(eqIdx);
                const QString rv = rawItem.mid(eqIdx + 1);
                if (keyRe.match(rk).hasMatch()) {
                    cands << rk << rv;
                }
            }
            for (const QString &cand : cands) {
                if (cand.isEmpty())
                    continue;
                for (const QString &dv : urlPercentDecodeVariants(cand)) {
                    if (urlHasEmbeddedCreds(dv, false))
                        return false;
                    const QString syn = decodeCredSyntaxOnly(dv);
                    if (syn != dv && urlHasEmbeddedCreds(syn, false))
                        return false;
                }
            }
        }
        return true;
    };
    if (!checkKvSection(parsed.query) || !checkKvSection(parsed.fragment))
        return false;
    return true;
}

bool validateUpstreamSchemaAndContent(QSqlDatabase &up, QHash<QString, QString> *metaOut, QString *errOut,
                                      bool requireFullSchema = false) {
    metaOut->clear();
    auto dropTempVocab = qScopeGuard([&] {
        QSqlQuery dq(up);
        dq.exec("DROP TABLE IF EXISTS temp._v_p_vocab");
        dq.exec("DROP TABLE IF EXISTS temp._v_s_vocab");
        dq.exec("DROP TABLE IF EXISTS temp._v_tok_v");
        dq.exec("DROP TABLE IF EXISTS temp._v_tok");
    });
    {
        QSqlQuery dq(up);
        dq.exec("DROP TABLE IF EXISTS temp._v_p_vocab");
        dq.exec("DROP TABLE IF EXISTS temp._v_s_vocab");
        dq.exec("DROP TABLE IF EXISTS temp._v_tok_v");
        dq.exec("DROP TABLE IF EXISTS temp._v_tok");
    }

    // Core F62: Run PRAGMA quick_check(1) on the open read-only connection so FTS5 shadow corruption is always caught.
    {
        QSqlQuery qc(up);
        if (!qc.exec("PRAGMA quick_check(1)") || !qc.next() || qc.value(0).toString() != QStringLiteral("ok") || qc.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db failed quick_check");
            return false;
        }
    }

    static const QSet<QString> allowedUpstreamTables = {
        QStringLiteral("meta"),
        QStringLiteral("categories"),
        QStringLiteral("problems"),
        QStringLiteral("problem_tags"),
        QStringLiteral("problem_sources"),
        QStringLiteral("problems_fts"),
        QStringLiteral("problems_fts_data"),
        QStringLiteral("problems_fts_idx"),
        QStringLiteral("problems_fts_docsize"),
        QStringLiteral("problems_fts_config"),
        QStringLiteral("problems_fts_content"),
        QStringLiteral("skills"),
        QStringLiteral("skill_docs"),
        QStringLiteral("skill_sections"),
        QStringLiteral("skill_sections_fts"),
        QStringLiteral("skill_sections_fts_data"),
        QStringLiteral("skill_sections_fts_idx"),
        QStringLiteral("skill_sections_fts_docsize"),
        QStringLiteral("skill_sections_fts_config"),
        QStringLiteral("skill_sections_fts_content"),
        QStringLiteral("assets"),
        QStringLiteral("sqlite_sequence"),
        QStringLiteral("sqlite_stat1"),
        QStringLiteral("sqlite_stat2"),
        QStringLiteral("sqlite_stat3"),
        QStringLiteral("sqlite_stat4"),
    };
    QHash<QString, QString> masterTypes;
    QHash<QString, QString> masterSql;
    QSqlQuery q(up);
    if (!q.exec("SELECT name, type, sql FROM sqlite_master WHERE type IN ('table', 'view', 'trigger')")) {
        if (errOut)
            *errOut = QStringLiteral("Failed inspecting upstream.db schema");
        return false;
    }
    while (q.next()) {
        const QString tname = q.value(0).toString();
        const QString ttype = q.value(1).toString();
        if (ttype == QStringLiteral("view") || ttype == QStringLiteral("trigger")) {
            if (errOut)
                *errOut = QStringLiteral("Refusing upstream.db with unexpected %1 '%2'").arg(ttype, tname);
            return false;
        }
        if (ttype == QStringLiteral("table") && !allowedUpstreamTables.contains(tname)) {
            if (errOut)
                *errOut = QStringLiteral("Refusing upstream.db with unexpected table '%1'").arg(tname);
            return false;
        }
        masterTypes.insert(tname, ttype);
        masterSql.insert(tname, q.value(2).toString());
    }

    if (masterTypes.value(QStringLiteral("meta")) != QStringLiteral("table")) {
        if (errOut)
            *errOut = QStringLiteral("upstream.db missing meta table");
        return false;
    }
    bool okCols = false;
    const QSet<QString> metaCols = tableColumnSet(up, QStringLiteral("meta"), &okCols);
    if (!okCols || metaCols != QSet<QString>{QStringLiteral("key"), QStringLiteral("value")}) {
        if (errOut)
            *errOut = QStringLiteral("upstream.db meta table schema invalid");
        return false;
    }
    if (!readMetaTableTextOnly(up, metaOut, errOut))
        return false;

    if (metaOut->value(QStringLiteral("schema_version")) != QStringLiteral("1")) {
        if (errOut)
            *errOut = QStringLiteral("Unsupported or missing upstream schema_version");
        return false;
    }

    const QString metaRepo = metaOut->value(QStringLiteral("upstream_repo"));
    if (!metaRepo.isEmpty() && !isValidRepoSlug(metaRepo)) {
        if (errOut)
            *errOut = QStringLiteral("upstream.db meta['upstream_repo'] is invalid");
        return false;
    }
    const QString rawCommit = metaOut->value(QStringLiteral("git_commit")).trimmed().toLower();
    if (!rawCommit.isEmpty() && !isValidGitCommit(rawCommit)) {
        if (errOut)
            *errOut = QStringLiteral("upstream.db meta['git_commit'] is invalid");
        return false;
    }
    if (metaOut->contains(QStringLiteral("git_commit")))
        metaOut->insert(QStringLiteral("git_commit"), rawCommit);

    if (const QString rawRouters = metaOut->value(QStringLiteral("expected_routers_json")); !rawRouters.isEmpty()) {
        QJsonParseError jerr;
        const QJsonDocument jdoc = QJsonDocument::fromJson(rawRouters.toUtf8(), &jerr);
        if (jerr.error != QJsonParseError::NoError || !jdoc.isArray()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db meta['expected_routers_json'] is invalid");
            return false;
        }
        for (const QJsonValue &rv : jdoc.array()) {
            if (!rv.isString() || !isValidSlug(rv.toString())) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db meta['expected_routers_json'] contains invalid router slug");
                return false;
            }
        }
    }
    for (const QString &dictKey : {QStringLiteral("aliases_json"), QStringLiteral("asset_hints_json")}) {
        const QString rawJson = metaOut->value(dictKey);
        if (rawJson.isEmpty())
            continue;
        QJsonParseError jerr;
        const QJsonDocument jdoc = QJsonDocument::fromJson(rawJson.toUtf8(), &jerr);
        if (jerr.error != QJsonParseError::NoError || !jdoc.isObject()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db meta['%1'] is invalid JSON string map").arg(dictKey);
            return false;
        }
        const QJsonObject obj = jdoc.object();
        for (auto it = obj.constBegin(); it != obj.constEnd(); ++it) {
            if (!it.value().isString()) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db meta['%1'] must be a string map").arg(dictKey);
                return false;
            }
        }
    }
    for (const QString &listKey : {QStringLiteral("topic_aliases_json"), QStringLiteral("discover_probes_json")}) {
        const QString rawJson = metaOut->value(listKey);
        if (rawJson.isEmpty())
            continue;
        QJsonParseError jerr;
        const QJsonDocument jdoc = QJsonDocument::fromJson(rawJson.toUtf8(), &jerr);
        if (jerr.error != QJsonParseError::NoError || !jdoc.isArray()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db meta['%1'] is invalid JSON string list").arg(listKey);
            return false;
        }
        for (const QJsonValue &lv : jdoc.array()) {
            if (!lv.isString()) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db meta['%1'] must be a string list").arg(listKey);
                return false;
            }
        }
    }
    if (const QString rawComp = metaOut->value(QStringLiteral("asset_companions_json")); !rawComp.isEmpty()) {
        QJsonParseError jerr;
        const QJsonDocument jdoc = QJsonDocument::fromJson(rawComp.toUtf8(), &jerr);
        if (jerr.error != QJsonParseError::NoError || !jdoc.isObject()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db meta['asset_companions_json'] is invalid JSON");
            return false;
        }
        const QJsonObject obj = jdoc.object();
        for (auto it = obj.constBegin(); it != obj.constEnd(); ++it) {
            if (!it.value().isArray()) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db meta['asset_companions_json'] must be a map of string lists");
                return false;
            }
            for (const QJsonValue &item : it.value().toArray()) {
                if (!item.isString()) {
                    if (errOut)
                        *errOut = QStringLiteral("upstream.db meta['asset_companions_json'] must be a map of string lists");
                    return false;
                }
            }
        }
    }

    static const QStringList corpusTables = {
        QStringLiteral("categories"), QStringLiteral("problems"), QStringLiteral("problem_tags"),
        QStringLiteral("problem_sources"), QStringLiteral("problems_fts"),
    };
    static const QStringList skillTables = {
        QStringLiteral("skills"), QStringLiteral("skill_docs"),
        QStringLiteral("skill_sections"), QStringLiteral("skill_sections_fts"),
    };

    bool hasCorpus = requireFullSchema;
    for (const QString &t : corpusTables) {
        if (masterTypes.contains(t))
            hasCorpus = true;
    }
    bool hasSkills = requireFullSchema;
    for (const QString &t : skillTables) {
        if (masterTypes.contains(t))
            hasSkills = true;
    }
    const bool hasAssets = requireFullSchema || masterTypes.contains(QStringLiteral("assets"));
    if (!hasCorpus && !hasSkills && !hasAssets) {
        if (errOut)
            *errOut = QStringLiteral("upstream.db contains no corpus, skills, or assets tables");
        return false;
    }

    auto hasReqCols = [&](const QString &tbl, const QSet<QString> &req) -> bool {
        bool ok = false;
        const QSet<QString> actual = tableColumnSet(up, tbl, &ok);
        return ok && actual.contains(req);
    };

    if (hasCorpus) {
        for (const QString &t : corpusTables) {
            if (masterTypes.value(t) != QStringLiteral("table")) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db missing corpus table: %1").arg(t);
                return false;
            }
        }
        if (!hasReqCols(QStringLiteral("categories"), {QStringLiteral("key"), QStringLiteral("label")})
            || !hasReqCols(QStringLiteral("problems"), {
                QStringLiteral("id"), QStringLiteral("slug"), QStringLiteral("title"), QStringLiteral("category"),
                QStringLiteral("symptom"), QStringLiteral("cause"), QStringLiteral("fix"), QStringLiteral("verify"),
                QStringLiteral("severity"), QStringLiteral("frequency"), QStringLiteral("danger"), QStringLiteral("audit_status"),
                QStringLiteral("audit_confidence"), QStringLiteral("audit_note"), QStringLiteral("cause_reconciled"),
                QStringLiteral("checked_against")})
            || !hasReqCols(QStringLiteral("problem_tags"), {QStringLiteral("problem_id"), QStringLiteral("tag")})
            || !hasReqCols(QStringLiteral("problem_sources"), {QStringLiteral("problem_id"), QStringLiteral("url")})) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db corpus table missing required columns");
            return false;
        }
        static const QString expectedProbFtsSql = QStringLiteral(
            "CREATE VIRTUAL TABLE problems_fts USING fts5("
            "symptom, title, cause, fix, tags, problem_id UNINDEXED, "
            "tokenize = \"unicode61 remove_diacritics 2\")");
        static const QSet<QString> expectedProbFtsCols = {
            QStringLiteral("symptom"), QStringLiteral("title"), QStringLiteral("cause"),
            QStringLiteral("fix"), QStringLiteral("tags"), QStringLiteral("problem_id"),
        };
        if (normalizeIndexSql(masterSql.value(QStringLiteral("problems_fts"))) != normalizeIndexSql(expectedProbFtsSql)) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db problems_fts schema invalid");
            return false;
        }
        bool okProbFtsCols = false;
        if (tableColumnSet(up, QStringLiteral("problems_fts"), &okProbFtsCols) != expectedProbFtsCols || !okProbFtsCols) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db problems_fts columns invalid");
            return false;
        }
        if (!q.exec("SELECT problem_id, bm25(problems_fts) FROM problems_fts WHERE problems_fts MATCH 'opinionatedprobeunlikelytoken' LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db problems_fts unusable");
            return false;
        }
        // Core F47 + F133: reject invalid column storage types and invalid UTF-8 in problems/categories/tags/sources/FTS.
        if (!q.exec("SELECT 1 FROM categories WHERE typeof(key) != 'text' OR typeof(label) != 'text' LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking categories column types");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db categories contains invalid column storage type");
            return false;
        }
        if (!q.exec("SELECT 1 FROM problems WHERE typeof(id) != 'integer' "
                    "OR typeof(slug) != 'text' OR typeof(symptom) != 'text' OR typeof(fix) != 'text' "
                    "OR typeof(title) NOT IN ('text','null') OR typeof(category) NOT IN ('text','null') "
                    "OR typeof(cause) NOT IN ('text','null') OR typeof(verify) NOT IN ('text','null') "
                    "OR typeof(severity) NOT IN ('text','null') OR typeof(frequency) NOT IN ('text','null') "
                    "OR typeof(danger) NOT IN ('text','null') OR typeof(audit_status) NOT IN ('text','null') "
                    "OR typeof(audit_confidence) NOT IN ('text','null') OR typeof(audit_note) NOT IN ('text','null') "
                    "OR typeof(cause_reconciled) NOT IN ('text','null') OR typeof(checked_against) NOT IN ('text','null') LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking problems text column types");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db problems contains invalid column storage type");
            return false;
        }
        if (!q.exec("SELECT 1 FROM problem_tags WHERE typeof(problem_id) != 'integer' OR typeof(tag) NOT IN ('text','null') LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking problem_tags column types");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db problem_tags contains invalid column storage type");
            return false;
        }
        if (!q.exec("SELECT 1 FROM problem_sources WHERE typeof(problem_id) != 'integer' OR typeof(url) != 'text' LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking problem_sources column types");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db problem_sources contains invalid column storage type");
            return false;
        }
        if (!q.exec("SELECT url FROM problem_sources")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking problem_sources URLs");
            return false;
        }
        while (q.next()) {
            const QString srcUrl = q.value(0).toString();
            if (srcUrl.trimmed().isEmpty()) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db problem_sources contains blank url");
                return false;
            }
            if (!isValidProblemSourceUrl(srcUrl)) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db problem_sources contains invalid url");
                return false;
            }
        }
        if (!q.exec("SELECT 1 FROM problem_tags t LEFT JOIN problems p ON p.id = t.problem_id WHERE p.id IS NULL LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking problem_tags foreign keys");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db problem_tags contains orphan problem_id");
            return false;
        }
        if (!q.exec("SELECT 1 FROM problem_sources s LEFT JOIN problems p ON p.id = s.problem_id WHERE p.id IS NULL LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking problem_sources foreign keys");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db problem_sources contains orphan problem_id");
            return false;
        }
        if (!q.exec("SELECT 1 FROM problems WHERE audit_status IS NULL "
                    "OR (audit_status COLLATE BINARY) NOT IN ('ok', 'corrected', 'unaudited', 'gapfill-unaudited') LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking problems audit_status");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db problems contains missing or invalid audit_status");
            return false;
        }
        if (!q.exec("SELECT 1 FROM problems p WHERE (p.audit_status COLLATE BINARY) IN ('ok', 'corrected') "
                    "AND NOT EXISTS (SELECT 1 FROM problem_sources s WHERE s.problem_id = p.id) LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking audited problem citations");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db audited problem missing problem_sources citation");
            return false;
        }
        auto checkUtf8Query = [&](const QString &sql, int colsCount, const QString &label) -> bool {
            if (!q.exec(sql)) {
                if (errOut)
                    *errOut = QStringLiteral("Failed reading UTF-8 text in %1").arg(label);
                return false;
            }
            while (q.next()) {
                for (int ci = 0; ci < colsCount; ++ci) {
                    if (!q.isNull(ci) && !isValidUtf8Bytes(q.value(ci).toByteArray())) {
                        if (errOut)
                            *errOut = QStringLiteral("upstream.db %1 contains invalid UTF-8 text").arg(label);
                        return false;
                    }
                }
            }
            return true;
        };
        if (!checkUtf8Query("SELECT CAST(key AS BLOB), CAST(label AS BLOB) FROM categories", 2, QStringLiteral("categories"))
            || !checkUtf8Query(
                "SELECT CAST(slug AS BLOB), CAST(title AS BLOB), CAST(category AS BLOB), "
                "CAST(symptom AS BLOB), CAST(cause AS BLOB), CAST(fix AS BLOB), CAST(verify AS BLOB), "
                "CAST(severity AS BLOB), CAST(frequency AS BLOB), CAST(danger AS BLOB), "
                "CAST(audit_status AS BLOB), CAST(audit_confidence AS BLOB), CAST(audit_note AS BLOB), "
                "CAST(cause_reconciled AS BLOB), CAST(checked_against AS BLOB) FROM problems",
                15, QStringLiteral("problems"))
            || !checkUtf8Query("SELECT CAST(tag AS BLOB) FROM problem_tags", 1, QStringLiteral("problem_tags"))
            || !checkUtf8Query("SELECT CAST(url AS BLOB) FROM problem_sources", 1, QStringLiteral("problem_sources"))
            || !checkUtf8Query(
                "SELECT CAST(symptom AS BLOB), CAST(title AS BLOB), CAST(cause AS BLOB), "
                "CAST(fix AS BLOB), CAST(tags AS BLOB), CAST(problem_id AS BLOB) FROM problems_fts",
                6, QStringLiteral("problems_fts"))) {
            return false;
        }
        if (!q.exec("SELECT 1 FROM problems_fts WHERE typeof(symptom) NOT IN ('text','null') "
                    "OR typeof(title) NOT IN ('text','null') OR typeof(cause) NOT IN ('text','null') "
                    "OR typeof(fix) NOT IN ('text','null') OR typeof(tags) NOT IN ('text','null') LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking problems_fts column types");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db problems_fts contains non-text value");
            return false;
        }

        qint64 pCount = -1;
        qint64 ftsCount = -2;
        qint64 ftsDistinct = -3;
        if (q.exec("SELECT count(*) FROM problems") && q.next())
            pCount = q.value(0).toLongLong();
        if (q.exec("SELECT count(*), count(DISTINCT problem_id) FROM problems_fts") && q.next()) {
            ftsCount = q.value(0).toLongLong();
            ftsDistinct = q.value(1).toLongLong();
        }
        if (pCount < 0 || pCount != ftsCount || pCount != ftsDistinct) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db problems_fts count mismatch");
            return false;
        }
        if (!q.exec("SELECT id, COALESCE(symptom,''), COALESCE(title,''), COALESCE(cause,''), COALESCE(fix,'') FROM problems "
                    "EXCEPT "
                    "SELECT problem_id, COALESCE(symptom,''), COALESCE(title,''), COALESCE(cause,''), COALESCE(fix,'') FROM problems_fts LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking problems_fts forward content parity");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db problems_fts content mismatch with problems");
            return false;
        }
        if (!q.exec("SELECT problem_id, COALESCE(symptom,''), COALESCE(title,''), COALESCE(cause,''), COALESCE(fix,'') FROM problems_fts "
                    "EXCEPT "
                    "SELECT id, COALESCE(symptom,''), COALESCE(title,''), COALESCE(cause,''), COALESCE(fix,'') FROM problems LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking problems_fts reverse content parity");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db problems_fts references mismatched or nonexistent problem");
            return false;
        }

        // UI F74 + Core F64: Reject orphan problem_tags rows regardless of whether tag text yields tokens.
        if (!q.exec("SELECT 1 FROM problem_tags t LEFT JOIN problems p ON p.id = t.problem_id WHERE p.id IS NULL LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking orphan problem_tags rows");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db problem_tags references nonexistent problem_id");
            return false;
        }

        // Per-problem_id tag set parity between problem_tags and problems_fts.tags.
        static const QRegularExpression wsTagRe(QStringLiteral("\\s+"));
        QHash<qint64, QSet<QString>> expectedTags;
        if (!q.exec("SELECT problem_id, tag FROM problem_tags")) {
            if (errOut)
                *errOut = QStringLiteral("Failed reading problem_tags for parity");
            return false;
        }
        while (q.next()) {
            const qint64 pid = q.value(0).toLongLong();
            for (const QString &t : q.value(1).toString().split(wsTagRe, Qt::SkipEmptyParts))
                expectedTags[pid].insert(t);
        }
        QSet<qint64> seenFtsPids;
        if (!q.exec("SELECT problem_id, COALESCE(tags, '') FROM problems_fts")) {
            if (errOut)
                *errOut = QStringLiteral("Failed reading problems_fts tags for parity");
            return false;
        }
        while (q.next()) {
            const qint64 pid = q.value(0).toLongLong();
            seenFtsPids.insert(pid);
            QSet<QString> actualTags;
            for (const QString &t : q.value(1).toString().split(wsTagRe, Qt::SkipEmptyParts))
                actualTags.insert(t);
            if (actualTags != expectedTags.value(pid)) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db problems_fts tags mismatch");
                return false;
            }
        }
        for (auto it = expectedTags.constBegin(); it != expectedTags.constEnd(); ++it) {
            if (!seenFtsPids.contains(it.key())) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db problem_tags references unindexed problem_id");
                return false;
            }
        }

        // UI F59 + Core F5 + Core F39: All-row FTS5 inverted index parity via SQLite fts5vocab + temp._v_tok.
        bool tokTablesCreated = false;
        auto sqliteHasTokens = [&](const QString &txt) -> bool {
            if (!tokTablesCreated) {
                QSqlQuery tq(up);
                if (!tq.exec("CREATE VIRTUAL TABLE temp._v_tok USING fts5(txt, tokenize = \"unicode61 remove_diacritics 2\")")
                    || !tq.exec("CREATE VIRTUAL TABLE temp._v_tok_v USING fts5vocab(temp, _v_tok, row)")) {
                    return true;
                }
                tokTablesCreated = true;
            }
            QSqlQuery tq(up);
            if (!tq.exec("DELETE FROM temp._v_tok"))
                return true;
            tq.prepare("INSERT INTO temp._v_tok(txt) VALUES (?)");
            tq.addBindValue(txt);
            if (!tq.exec() || !tq.exec("SELECT 1 FROM temp._v_tok_v LIMIT 1"))
                return true;
            return tq.next();
        };

        if (!q.exec("CREATE VIRTUAL TABLE temp._v_p_vocab USING fts5vocab(main, problems_fts, instance)")) {
            if (errOut)
                *errOut = QStringLiteral("Failed creating temp._v_p_vocab: %1").arg(q.lastError().text());
            return false;
        }
        if (q.exec("SELECT term, doc FROM temp._v_p_vocab LIMIT 1") && q.next()) {
            QString esc = q.value(0).toString();
            esc.replace('"', QStringLiteral("\"\""));
            const QVariant docId = q.value(1);
            QSqlQuery pq(up);
            pq.prepare("SELECT rowid, bm25(problems_fts) FROM problems_fts WHERE problems_fts MATCH ? AND rowid = ? LIMIT 1");
            pq.addBindValue('"' + esc + '"');
            pq.addBindValue(docId);
            if (!pq.exec() || !pq.next()) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db problems_fts real search probe failed");
                return false;
            }
        } else {
            if (!q.exec("SELECT rowid, bm25(problems_fts) FROM problems_fts WHERE problems_fts MATCH 'probe' LIMIT 1")) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db problems_fts probe failed");
                return false;
            }
        }
        QSet<QPair<qint64, QString>> pIndexedCols;
        if (!q.exec("SELECT DISTINCT doc, col FROM temp._v_p_vocab")) {
            if (errOut)
                *errOut = QStringLiteral("Failed reading temp._v_p_vocab");
            return false;
        }
        while (q.next())
            pIndexedCols.insert(qMakePair(q.value(0).toLongLong(), q.value(1).toString()));
        static const QStringList pFtsCols = {
            QStringLiteral("symptom"), QStringLiteral("title"), QStringLiteral("cause"),
            QStringLiteral("fix"), QStringLiteral("tags"),
        };
        if (!q.exec("SELECT rowid, COALESCE(symptom,''), COALESCE(title,''), COALESCE(cause,''), COALESCE(fix,''), COALESCE(tags,'') FROM problems_fts")) {
            if (errOut)
                *errOut = QStringLiteral("Failed scanning problems_fts rows");
            return false;
        }
        while (q.next()) {
            const qint64 rid = q.value(0).toLongLong();
            for (int ci = 0; ci < pFtsCols.size(); ++ci) {
                const QString txt = q.value(ci + 1).toString();
                if (!txt.isEmpty() && !pIndexedCols.contains(qMakePair(rid, pFtsCols.at(ci))) && sqliteHasTokens(txt)) {
                    if (errOut)
                        *errOut = QStringLiteral("upstream.db problems_fts missing FTS5 postings for searchable content");
                    return false;
                }
            }
        }
    }

    if (hasSkills) {
        for (const QString &t : skillTables) {
            if (masterTypes.value(t) != QStringLiteral("table")) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db missing skill table: %1").arg(t);
                return false;
            }
        }
        if (!hasReqCols(QStringLiteral("skills"), {QStringLiteral("name"), QStringLiteral("description"), QStringLiteral("files_json")})
            || !hasReqCols(QStringLiteral("skill_docs"), {
                QStringLiteral("id"), QStringLiteral("skill_name"), QStringLiteral("filename"),
                QStringLiteral("title"), QStringLiteral("body")})
            || !hasReqCols(QStringLiteral("skill_sections"), {
                QStringLiteral("id"), QStringLiteral("section_id"), QStringLiteral("skill_name"),
                QStringLiteral("filename"), QStringLiteral("heading"), QStringLiteral("level"),
                QStringLiteral("seq"), QStringLiteral("body")})) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db skills table missing required columns");
            return false;
        }
        static const QString expectedSecFtsSql = QStringLiteral(
            "CREATE VIRTUAL TABLE skill_sections_fts USING fts5("
            "heading, skill_name, filename, body, section_id UNINDEXED, "
            "tokenize = \"unicode61 remove_diacritics 2\")");
        static const QSet<QString> expectedSecFtsCols = {
            QStringLiteral("heading"), QStringLiteral("skill_name"), QStringLiteral("filename"),
            QStringLiteral("body"), QStringLiteral("section_id"),
        };
        if (normalizeIndexSql(masterSql.value(QStringLiteral("skill_sections_fts"))) != normalizeIndexSql(expectedSecFtsSql)) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db skill_sections_fts schema invalid");
            return false;
        }
        bool okSecFtsCols = false;
        if (tableColumnSet(up, QStringLiteral("skill_sections_fts"), &okSecFtsCols) != expectedSecFtsCols || !okSecFtsCols) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db skill_sections_fts columns invalid");
            return false;
        }
        if (!q.exec("SELECT section_id, bm25(skill_sections_fts) FROM skill_sections_fts WHERE skill_sections_fts MATCH 'opinionatedprobeunlikelytoken' LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db skill_sections_fts unusable");
            return false;
        }
        if (!q.exec("SELECT 1 FROM skills WHERE typeof(name) != 'text' "
                    "OR typeof(description) != 'text' "
                    "OR typeof(files_json) != 'text' LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking skills column types");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db skills contains invalid column storage type");
            return false;
        }
        if (!q.exec("SELECT CAST(name AS BLOB), CAST(description AS BLOB), CAST(files_json AS BLOB) FROM skills")) {
            if (errOut)
                *errOut = QStringLiteral("Failed reading skills UTF-8 text");
            return false;
        }
        while (q.next()) {
            for (int ci = 0; ci < 3; ++ci) {
                if (!q.isNull(ci) && !isValidUtf8Bytes(q.value(ci).toByteArray())) {
                    if (errOut)
                        *errOut = QStringLiteral("upstream.db skills contains invalid UTF-8 text");
                    return false;
                }
            }
        }
        if (!q.exec("SELECT 1 FROM skill_docs WHERE typeof(id) != 'integer' "
                    "OR typeof(skill_name) != 'text' OR typeof(filename) != 'text' "
                    "OR typeof(title) NOT IN ('text','null') OR typeof(body) != 'text' LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking skill_docs column types");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db skill_docs contains invalid column storage type");
            return false;
        }
        QSet<QPair<QString, QString>> docKeys;
        if (!q.exec("SELECT CAST(skill_name AS BLOB), CAST(filename AS BLOB), CAST(title AS BLOB), CAST(body AS BLOB) FROM skill_docs")) {
            if (errOut)
                *errOut = QStringLiteral("Failed reading skill_docs UTF-8 content");
            return false;
        }
        while (q.next()) {
            const QByteArray sBytes = q.value(0).toByteArray();
            const QByteArray fBytes = q.value(1).toByteArray();
            const QByteArray bBytes = q.value(3).toByteArray();
            if (!isValidUtf8Bytes(sBytes) || !isValidUtf8Bytes(fBytes)
                || (!q.isNull(2) && !isValidUtf8Bytes(q.value(2).toByteArray()))
                || !isValidUtf8Bytes(bBytes)) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db skill_docs contains invalid UTF-8 text");
                return false;
            }
            docKeys.insert(qMakePair(QString::fromUtf8(sBytes), QString::fromUtf8(fBytes)));
        }
        if (!q.exec("SELECT name, files_json FROM skills")) {
            if (errOut)
                *errOut = QStringLiteral("Failed reading skills files_json");
            return false;
        }
        while (q.next()) {
            const QString sname = q.value(0).toString();
            const QByteArray rawFj = q.value(1).toString().toUtf8();
            QJsonParseError jErr;
            const QJsonDocument fjDoc = QJsonDocument::fromJson(rawFj, &jErr);
            if (jErr.error != QJsonParseError::NoError || !fjDoc.isArray()) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db skills.files_json invalid JSON array for %1").arg(sname);
                return false;
            }
            if (!docKeys.contains(qMakePair(sname, QStringLiteral("SKILL.md")))) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db skill %1 missing required SKILL.md document").arg(sname);
                return false;
            }
            const QJsonArray arr = fjDoc.array();
            bool hasSkillMd = false;
            for (const QJsonValue &v : arr) {
                if (!v.isString()) {
                    if (errOut)
                        *errOut = QStringLiteral("upstream.db skills.files_json contains non-string entry for %1").arg(sname);
                    return false;
                }
                const QString fn = v.toString();
                if (fn == QLatin1String("SKILL.md"))
                    hasSkillMd = true;
                if (!docKeys.contains(qMakePair(sname, fn))) {
                    if (errOut)
                        *errOut = QStringLiteral("upstream.db skill %1 files_json references missing document %2")
                                      .arg(sname, fn);
                    return false;
                }
            }
            if (!hasSkillMd) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db skill %1 files_json missing required SKILL.md").arg(sname);
                return false;
            }
        }
        // Core F47 + UI F66 + F126 + F133: reject invalid column types/levels and invalid UTF-8 in skill_sections and skill_sections_fts.
        if (!q.exec("SELECT 1 FROM skill_sections WHERE typeof(id) != 'integer' "
                    "OR typeof(level) != 'integer' OR level NOT IN (1, 2, 3) "
                    "OR typeof(seq) NOT IN ('integer','null') "
                    "OR typeof(section_id) != 'text' OR typeof(heading) NOT IN ('text','null') "
                    "OR typeof(skill_name) NOT IN ('text','null') OR typeof(filename) NOT IN ('text','null') "
                    "OR typeof(body) NOT IN ('text','null') LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking skill_sections column types");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db skill_sections contains invalid column storage type or heading level");
            return false;
        }
        if (!q.exec("SELECT 1 FROM skill_sections_fts WHERE typeof(section_id) != 'text' "
                    "OR typeof(heading) NOT IN ('text','null') "
                    "OR typeof(skill_name) NOT IN ('text','null') OR typeof(filename) NOT IN ('text','null') "
                    "OR typeof(body) NOT IN ('text','null') LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking skill_sections_fts column types");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db skill_sections_fts contains non-text value");
            return false;
        }
        auto checkSectionUtf8 = [&](const QString &sql, int colsCount, const QString &label) -> bool {
            if (!q.exec(sql)) {
                if (errOut)
                    *errOut = QStringLiteral("Failed reading UTF-8 text in %1").arg(label);
                return false;
            }
            while (q.next()) {
                for (int ci = 0; ci < colsCount; ++ci) {
                    if (!q.isNull(ci) && !isValidUtf8Bytes(q.value(ci).toByteArray())) {
                        if (errOut)
                            *errOut = QStringLiteral("upstream.db %1 contains invalid UTF-8 text").arg(label);
                        return false;
                    }
                }
            }
            return true;
        };
        if (!checkSectionUtf8(
                "SELECT CAST(section_id AS BLOB), CAST(skill_name AS BLOB), CAST(filename AS BLOB), "
                "CAST(heading AS BLOB), CAST(body AS BLOB) FROM skill_sections",
                5, QStringLiteral("skill_sections"))
            || !checkSectionUtf8(
                "SELECT CAST(heading AS BLOB), CAST(skill_name AS BLOB), CAST(filename AS BLOB), "
                "CAST(body AS BLOB), CAST(section_id AS BLOB) FROM skill_sections_fts",
                5, QStringLiteral("skill_sections_fts"))) {
            return false;
        }

        qint64 sCount = -1;
        qint64 ftsCount = -2;
        qint64 ftsDistinct = -3;
        if (q.exec("SELECT count(*) FROM skill_sections") && q.next())
            sCount = q.value(0).toLongLong();
        if (q.exec("SELECT count(*), count(DISTINCT section_id) FROM skill_sections_fts") && q.next()) {
            ftsCount = q.value(0).toLongLong();
            ftsDistinct = q.value(1).toLongLong();
        }
        if (sCount < 0 || sCount != ftsCount || sCount != ftsDistinct) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db skill_sections_fts count mismatch");
            return false;
        }
        if (!q.exec("SELECT section_id, COALESCE(heading,''), COALESCE(skill_name,''), COALESCE(filename,''), COALESCE(body,'') FROM skill_sections "
                    "EXCEPT "
                    "SELECT section_id, COALESCE(heading,''), COALESCE(skill_name,''), COALESCE(filename,''), COALESCE(body,'') FROM skill_sections_fts LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking skill_sections_fts forward content parity");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db skill_sections_fts content mismatch with skill_sections");
            return false;
        }
        if (!q.exec("SELECT section_id, COALESCE(heading,''), COALESCE(skill_name,''), COALESCE(filename,''), COALESCE(body,'') FROM skill_sections_fts "
                    "EXCEPT "
                    "SELECT section_id, COALESCE(heading,''), COALESCE(skill_name,''), COALESCE(filename,''), COALESCE(body,'') FROM skill_sections LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking skill_sections_fts reverse content parity");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db skill_sections_fts references mismatched or nonexistent section");
            return false;
        }

        bool tokTablesCreated = false;
        auto sqliteHasTokens = [&](const QString &txt) -> bool {
            if (!tokTablesCreated) {
                QSqlQuery tq(up);
                if (!tq.exec("CREATE VIRTUAL TABLE IF NOT EXISTS temp._v_tok USING fts5(txt, tokenize = \"unicode61 remove_diacritics 2\")")
                    || !tq.exec("CREATE VIRTUAL TABLE IF NOT EXISTS temp._v_tok_v USING fts5vocab(temp, _v_tok, row)")) {
                    return true;
                }
                tokTablesCreated = true;
            }
            QSqlQuery tq(up);
            if (!tq.exec("DELETE FROM temp._v_tok"))
                return true;
            tq.prepare("INSERT INTO temp._v_tok(txt) VALUES (?)");
            tq.addBindValue(txt);
            if (!tq.exec() || !tq.exec("SELECT 1 FROM temp._v_tok_v LIMIT 1"))
                return true;
            return tq.next();
        };
        if (!q.exec("CREATE VIRTUAL TABLE temp._v_s_vocab USING fts5vocab(main, skill_sections_fts, instance)")) {
            if (errOut)
                *errOut = QStringLiteral("Failed creating temp._v_s_vocab: %1").arg(q.lastError().text());
            return false;
        }
        if (q.exec("SELECT term, doc FROM temp._v_s_vocab LIMIT 1") && q.next()) {
            QString esc = q.value(0).toString();
            esc.replace('"', QStringLiteral("\"\""));
            const QVariant docId = q.value(1);
            QSqlQuery sq(up);
            sq.prepare("SELECT rowid, bm25(skill_sections_fts) FROM skill_sections_fts WHERE skill_sections_fts MATCH ? AND rowid = ? LIMIT 1");
            sq.addBindValue('"' + esc + '"');
            sq.addBindValue(docId);
            if (!sq.exec() || !sq.next()) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db skill_sections_fts real search probe failed");
                return false;
            }
        } else {
            if (!q.exec("SELECT rowid, bm25(skill_sections_fts) FROM skill_sections_fts WHERE skill_sections_fts MATCH 'probe' LIMIT 1")) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db skill_sections_fts probe failed");
                return false;
            }
        }
        QSet<QPair<qint64, QString>> sIndexedCols;
        if (!q.exec("SELECT DISTINCT doc, col FROM temp._v_s_vocab")) {
            if (errOut)
                *errOut = QStringLiteral("Failed reading temp._v_s_vocab");
            return false;
        }
        while (q.next())
            sIndexedCols.insert(qMakePair(q.value(0).toLongLong(), q.value(1).toString()));
        static const QStringList sFtsCols = {
            QStringLiteral("heading"), QStringLiteral("skill_name"),
            QStringLiteral("filename"), QStringLiteral("body"),
        };
        if (!q.exec("SELECT rowid, COALESCE(heading,''), COALESCE(skill_name,''), COALESCE(filename,''), COALESCE(body,'') FROM skill_sections_fts")) {
            if (errOut)
                *errOut = QStringLiteral("Failed scanning skill_sections_fts rows");
            return false;
        }
        while (q.next()) {
            const qint64 rid = q.value(0).toLongLong();
            for (int ci = 0; ci < sFtsCols.size(); ++ci) {
                const QString txt = q.value(ci + 1).toString();
                if (!txt.isEmpty() && !sIndexedCols.contains(qMakePair(rid, sFtsCols.at(ci))) && sqliteHasTokens(txt)) {
                    if (errOut)
                        *errOut = QStringLiteral("upstream.db skill_sections_fts missing FTS5 postings for searchable content");
                    return false;
                }
            }
        }
    }

    if (hasAssets) {
        if (masterTypes.value(QStringLiteral("assets")) != QStringLiteral("table")
            || !hasReqCols(QStringLiteral("assets"), {
                QStringLiteral("name"), QStringLiteral("skill_name"), QStringLiteral("filename"),
                QStringLiteral("mode"), QStringLiteral("sha256"), QStringLiteral("size"), QStringLiteral("content")})) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db assets table missing required columns");
            return false;
        }
        if (!q.exec("SELECT 1 FROM assets WHERE typeof(name) != 'text' "
                    "OR typeof(skill_name) != 'text' OR typeof(filename) != 'text' "
                    "OR typeof(sha256) NOT IN ('text','null') "
                    "OR typeof(mode) NOT IN ('integer','null') "
                    "OR (mode IS NOT NULL AND (mode < 0 OR mode > 511)) "
                    "OR typeof(size) NOT IN ('integer','null') "
                    "OR (size IS NOT NULL AND size < 0) "
                    "OR typeof(content) != 'blob' LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed checking assets column types");
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db assets contains invalid column storage type");
            return false;
        }
        if (!q.exec("SELECT CAST(name AS BLOB), CAST(skill_name AS BLOB), CAST(filename AS BLOB), CAST(sha256 AS BLOB) FROM assets")) {
            if (errOut)
                *errOut = QStringLiteral("Failed reading assets UTF-8 text");
            return false;
        }
        while (q.next()) {
            for (int ci = 0; ci < 4; ++ci) {
                if (!q.isNull(ci) && !isValidUtf8Bytes(q.value(ci).toByteArray())) {
                    if (errOut)
                        *errOut = QStringLiteral("upstream.db assets contains invalid UTF-8 text");
                    return false;
                }
            }
        }
        if (!q.exec("SELECT name, sha256, size, content FROM assets")) {
            if (errOut)
                *errOut = QStringLiteral("Failed reading assets content for verification");
            return false;
        }
        while (q.next()) {
            const QString aName = q.value(0).toString();
            const QString aSha = q.value(1).toString();
            const QVariant aSizeVar = q.value(2);
            const QByteArray aContent = q.value(3).toByteArray();
            if (aSizeVar.isNull() || aSizeVar.toLongLong() != aContent.size()) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db asset %1 size does not match stored content").arg(aName);
                return false;
            }
            const QString expSha = QString::fromLatin1(QCryptographicHash::hash(aContent, QCryptographicHash::Sha256).toHex());
            if (aSha.isEmpty() || aSha.toLower() != expSha) {
                if (errOut)
                    *errOut = QStringLiteral("upstream.db asset %1 sha256 does not match stored content").arg(aName);
                return false;
            }
        }
    }
    return true;
}

QStringList collectDiscoverableUpstreamPaths() {
    QStringList out;
    if (const QString env = qEnvironmentVariable("OPINIONATED_UPSTREAM_DB"); !env.isEmpty())
        out << env;
    if (const QString env = qEnvironmentVariable("TDOS_UPSTREAM_DB"); !env.isEmpty())
        out << env;
    const QDir skillsRoot(QDir::homePath() + "/.agents/skills");
    if (skillsRoot.exists()) {
        for (const QFileInfo &sd : skillsRoot.entryInfoList(QDir::Dirs | QDir::NoDotAndDotDot, QDir::Name)) {
            const QString up = sd.absoluteFilePath() + "/data/upstream.db";
            if (QFileInfo::exists(up))
                out << up;
        }
    }
    return out;
}

QHash<QString, QString> collectDiscoverableRenderedRoots() {
    QHash<QString, QString> roots;
    for (const QString &cand : collectDiscoverableUpstreamPaths()) {
        if (!QFileInfo::exists(cand))
            continue;
        const QString canon = QFileInfo(cand).canonicalFilePath();
        if (canon.isEmpty() || !roots.value(canon).isEmpty())
            continue;
        const QString root = findRenderedPackRootFromUpstream(cand);
        if (!root.isEmpty())
            roots.insert(canon, root);
    }
    return roots;
}

QString recoverRenderedPackRoot(const QString &upstreamDb, const QHash<QString, QString> *precomputed = nullptr) {
    if (upstreamDb.isEmpty())
        return {};
    const QString direct = findRenderedPackRootFromUpstream(upstreamDb);
    if (!direct.isEmpty())
        return direct;
    const QString canon = QFileInfo(upstreamDb).canonicalFilePath();
    if (canon.isEmpty())
        return {};
    if (precomputed)
        return precomputed->value(canon);
    return collectDiscoverableRenderedRoots().value(canon);
}

template <typename RecordList>
bool checkPackPathAliases(const QString &packId, const QString &upstreamDb, const QString &localDb,
                          const RecordList &existing, const QStringList &discoveredUpstreams,
                          const QString &registryPath, QString *errOut) {
    if (dbPathsAlias(upstreamDb, localDb, DbFamilyRole::Upstream, DbFamilyRole::Local)
        || dbPathsAlias(upstreamDb, registryPath, DbFamilyRole::Upstream, DbFamilyRole::Registry)
        || dbPathsAlias(localDb, registryPath, DbFamilyRole::Local, DbFamilyRole::Registry)) {
        if (errOut)
            *errOut = QStringLiteral("Refusing aliased database path between upstream, local, and registry (%1)").arg(packId);
        return false;
    }
    for (const QString &discUp : discoveredUpstreams) {
        if (dbPathsAlias(localDb, discUp, DbFamilyRole::Local, DbFamilyRole::Upstream)) {
            if (errOut)
                *errOut = QStringLiteral("Refusing local_db aliased with discovered upstream.db (%1)").arg(packId);
            return false;
        }
    }
    for (const auto &other : existing) {
        if (other.id == packId)
            continue;
        if (dbPathsAlias(localDb, other.localDb, DbFamilyRole::Local, DbFamilyRole::Local)
            || dbPathsAlias(localDb, other.upstreamDb, DbFamilyRole::Local, DbFamilyRole::Upstream)
            || dbPathsAlias(upstreamDb, other.localDb, DbFamilyRole::Upstream, DbFamilyRole::Local)
            || dbPathsAlias(upstreamDb, other.upstreamDb, DbFamilyRole::Upstream, DbFamilyRole::Upstream)) {
            if (errOut)
                *errOut = QStringLiteral("Refusing cross-pack database alias between %1 and %2").arg(packId, other.id);
            return false;
        }
    }
    return true;
}

bool readAndValidateUpstreamMeta(const QString &dbPath, QHash<QString, QString> *metaOut,
                                 QString *errOut = nullptr, bool requireFullSchema = false) {
    if (metaOut)
        metaOut->clear();
    if (dbPath.isEmpty() || !QFileInfo::exists(dbPath))
        return false;
    const QString tmpName = QStringLiteral("opinionated_valmeta_%1").arg(g_connSeq.fetch_add(1));
    bool ok = false;
    {
        QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", tmpName);
        db.setDatabaseName(dbPath);
        db.setConnectOptions("QSQLITE_OPEN_READONLY");
        if (db.open()) {
            ok = validateUpstreamSchemaAndContent(db, metaOut, errOut, requireFullSchema);
            db.close();
        }
    }
    QSqlDatabase::removeDatabase(tmpName);
    if (!ok && metaOut)
        metaOut->clear();
    return ok;
}

QString computeLocalEntryDigest(const QSqlQuery &q) {
    QCryptographicHash h(QCryptographicHash::Sha256);
    for (int i = 0; i < 12; ++i) {
        if (q.isNull(i)) {
            h.addData(QByteArrayView("N\0", 2));
        } else {
            const QByteArray val = q.value(i).toString().toUtf8();
            h.addData(QByteArrayView("V", 1));
            h.addData(QByteArray::number(val.size()));
            h.addData(QByteArrayView(":", 1));
            h.addData(val);
            h.addData(QByteArrayView("\0", 1));
        }
    }
    return QString::fromLatin1(h.result().toHex());
}

QString nonNull(const QString &s) {
    return s.isNull() ? QStringLiteral("") : s;
}

bool updateAutoAllocatedIdMarkerTx(QSqlDatabase &loc, const QString &entryId, bool markAuto, QString *errOut) {
    QSqlQuery sel(loc);
    if (!sel.exec("SELECT typeof(value), CAST(value AS BLOB) FROM local_meta WHERE key = 'auto_allocated_ids'")) {
        if (errOut)
            *errOut = QStringLiteral("Failed reading auto_allocated_ids: %1").arg(sel.lastError().text());
        return false;
    }
    QStringList kept;
    if (sel.next()) {
        if (sel.value(0).toString() != QLatin1String("text")) {
            if (errOut)
                *errOut = QStringLiteral("local_meta.auto_allocated_ids has non-text storage type");
            return false;
        }
        const QByteArray rawBytes = sel.value(1).toByteArray();
        if (!isValidUtf8Bytes(rawBytes)) {
            if (errOut)
                *errOut = QStringLiteral("local_meta.auto_allocated_ids contains invalid UTF-8 text");
            return false;
        }
        QJsonParseError perr;
        const QJsonDocument doc = QJsonDocument::fromJson(rawBytes, &perr);
        if (perr.error != QJsonParseError::NoError || !doc.isArray()) {
            if (errOut)
                *errOut = QStringLiteral("local_meta.auto_allocated_ids contains invalid JSON");
            return false;
        }
        for (const QJsonValue &v : doc.array()) {
            if (!v.isString()) {
                if (errOut)
                    *errOut = QStringLiteral("local_meta.auto_allocated_ids must contain only string IDs");
                return false;
            }
            const QString s = v.toString();
            if (!s.isEmpty() && !kept.contains(s))
                kept << s;
        }
    }

    bool changed = false;
    if (markAuto) {
        if (!kept.contains(entryId)) {
            kept << entryId;
            changed = true;
        }
    } else {
        if (kept.removeAll(entryId) > 0)
            changed = true;
    }
    if (!changed)
        return true;

    std::sort(kept.begin(), kept.end());
    QJsonArray outArr;
    for (const QString &s : kept)
        outArr.append(s);
    const QString encoded = QString::fromUtf8(QJsonDocument(outArr).toJson(QJsonDocument::Compact));

    QSqlQuery upd(loc);
    upd.prepare(
        "INSERT INTO local_meta(key, value) VALUES ('auto_allocated_ids', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value");
    upd.addBindValue(encoded);
    if (!upd.exec()) {
        if (errOut)
            *errOut = QStringLiteral("Failed updating auto_allocated_ids: %1").arg(upd.lastError().text());
        return false;
    }
    return true;
}

QString upstreamFileGeneration(const QString &path) {
    if (path.isEmpty())
        return {};
    struct stat st {};
    const QByteArray encoded = QFile::encodeName(path);
    if (::stat(encoded.constData(), &st) != 0) {
        if (errno == ENOENT)
            return QStringLiteral("__ABSENT__");
        return {};
    }
    if (!S_ISREG(st.st_mode))
        return {};
    return QStringLiteral("%1:%2:%3:%4:%5")
        .arg(static_cast<quint64>(st.st_dev))
        .arg(static_cast<quint64>(st.st_ino))
        .arg(static_cast<qint64>(st.st_size))
        .arg(static_cast<qint64>(st.st_mtim.tv_sec))
        .arg(static_cast<qint64>(st.st_mtim.tv_nsec));
}

bool validateLocalEntriesTypesAndActive(QSqlDatabase &db, const QSet<QString> &cols, QString *errOut) {
    QSqlQuery q(db);
    if (!q.exec("SELECT 1 FROM local_entries WHERE "
                "typeof(id) != 'text' OR typeof(kind) != 'text' OR typeof(title) != 'text' "
                "OR typeof(body) != 'text' OR typeof(created_at) != 'text' OR typeof(updated_at) != 'text' "
                "OR (summary IS NOT NULL AND typeof(summary) != 'text') "
                "OR (tags IS NOT NULL AND typeof(tags) != 'text') "
                "OR (supersedes IS NOT NULL AND typeof(supersedes) != 'text') "
                "OR typeof(active) != 'integer' OR active NOT IN (0, 1) "
                "OR kind NOT IN ('override', 'device', 'env', 'logbook') LIMIT 1")) {
        if (errOut)
            *errOut = QStringLiteral("Failed validating local_entries row types/active values: %1").arg(q.lastError().text());
        return false;
    }
    if (q.next()) {
        if (errOut)
            *errOut = QStringLiteral("local.db local_entries contains invalid storage types, kind, or active flag");
        return false;
    }
    if (cols.contains(QStringLiteral("source_slug"))) {
        if (!q.exec("SELECT 1 FROM local_entries WHERE typeof(source_slug) != 'text' LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed validating local_entries.source_slug type: %1").arg(q.lastError().text());
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("local.db local_entries.source_slug contains non-text storage type");
            return false;
        }
    }
    if (cols.contains(QStringLiteral("relation"))) {
        if (!q.exec("SELECT 1 FROM local_entries WHERE typeof(relation) != 'text' LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed validating local_entries.relation type: %1").arg(q.lastError().text());
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("local.db local_entries.relation contains non-text storage type");
            return false;
        }
    }
    QStringList utf8SelectCols = {
        QStringLiteral("CAST(id AS BLOB)"),
        QStringLiteral("CAST(kind AS BLOB)"),
        QStringLiteral("CAST(title AS BLOB)"),
        QStringLiteral("CAST(summary AS BLOB)"),
        QStringLiteral("CAST(body AS BLOB)"),
        QStringLiteral("CAST(tags AS BLOB)"),
        QStringLiteral("CAST(supersedes AS BLOB)"),
        QStringLiteral("CAST(created_at AS BLOB)"),
        QStringLiteral("CAST(updated_at AS BLOB)"),
    };
    if (cols.contains(QStringLiteral("source_slug")))
        utf8SelectCols << QStringLiteral("CAST(source_slug AS BLOB)");
    if (cols.contains(QStringLiteral("relation")))
        utf8SelectCols << QStringLiteral("CAST(relation AS BLOB)");
    if (!q.exec(QStringLiteral("SELECT %1 FROM local_entries").arg(utf8SelectCols.join(QStringLiteral(", "))))) {
        if (errOut)
            *errOut = QStringLiteral("Failed reading local_entries UTF-8 content: %1").arg(q.lastError().text());
        return false;
    }
    while (q.next()) {
        for (int ci = 0; ci < utf8SelectCols.size(); ++ci) {
            if (!q.isNull(ci) && !isValidUtf8Bytes(q.value(ci).toByteArray())) {
                if (errOut)
                    *errOut = QStringLiteral("local.db local_entries contains invalid UTF-8 text");
                return false;
            }
        }
    }
    if (db.tables().contains(QStringLiteral("local_meta"))) {
        if (!q.exec("SELECT 1 FROM local_meta WHERE typeof(key) != 'text' OR typeof(value) != 'text' LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed validating local_meta storage types: %1").arg(q.lastError().text());
            return false;
        }
        if (q.next()) {
            if (errOut)
                *errOut = QStringLiteral("local.db local_meta contains non-text storage type");
            return false;
        }
        if (!q.exec("SELECT CAST(key AS BLOB), CAST(value AS BLOB) FROM local_meta")) {
            if (errOut)
                *errOut = QStringLiteral("Failed reading local_meta UTF-8 content: %1").arg(q.lastError().text());
            return false;
        }
        while (q.next()) {
            if ((!q.isNull(0) && !isValidUtf8Bytes(q.value(0).toByteArray()))
                || (!q.isNull(1) && !isValidUtf8Bytes(q.value(1).toByteArray()))) {
                if (errOut)
                    *errOut = QStringLiteral("local.db local_meta contains invalid UTF-8 text");
                return false;
            }
        }
        if (!q.exec("SELECT key, value FROM local_meta WHERE key IN ('schema_version', 'storage_mode')")) {
            if (errOut)
                *errOut = QStringLiteral("Failed validating local_meta values: %1").arg(q.lastError().text());
            return false;
        }
        while (q.next()) {
            const QString k = q.value(0).toString();
            const QString v = q.value(1).toString();
            if (k == QLatin1String("schema_version") && v != QLatin1String("1") && v != QLatin1String("2")) {
                if (errOut)
                    *errOut = QStringLiteral("Unsupported local.db schema_version: %1").arg(v);
                return false;
            }
            if (k == QLatin1String("storage_mode") && v != QLatin1String("sqlite") && v != QLatin1String("jsonl-cache")) {
                if (errOut)
                    *errOut = QStringLiteral("Unsupported local.db storage_mode: %1").arg(v);
                return false;
            }
        }
    }
    return true;
}

bool verifyLocalFtsParity(QSqlDatabase &db, QString *errOut) {
    QSqlQuery q(db);
    if (!q.exec("SELECT type, sql FROM sqlite_master WHERE name = 'local_fts' LIMIT 1")) {
        if (errOut)
            *errOut = QStringLiteral("Failed checking local_fts existence: %1").arg(q.lastError().text());
        return false;
    }
    if (!q.next() || q.value(0).toString() != QStringLiteral("table")) {
        if (errOut)
            *errOut = QStringLiteral("local_fts table is missing from local.db");
        return false;
    }
    if (normalizeSql(q.value(1).toString()) != normalizeSql(QString::fromLatin1(kLocalFtsCanonicalSql))) {
        if (errOut)
            *errOut = QStringLiteral("Refusing incompatible or custom local_fts table in local.db");
        return false;
    }
    static const QSet<QString> reqFtsCols = {
        QStringLiteral("title"), QStringLiteral("summary"), QStringLiteral("supersedes"),
        QStringLiteral("tags"), QStringLiteral("body"), QStringLiteral("entry_id"),
    };
    bool okFtsCols = false;
    const QSet<QString> ftsCols = tableColumnSet(db, QStringLiteral("local_fts"), &okFtsCols);
    if (!okFtsCols || ftsCols != reqFtsCols) {
        if (errOut)
            *errOut = QStringLiteral("local_fts columns do not match canonical FTS5 schema");
        return false;
    }
    if (!q.exec("SELECT entry_id FROM local_fts WHERE local_fts MATCH 'probe' LIMIT 0")) {
        if (errOut)
            *errOut = QStringLiteral("local_fts FTS5 probe failed: %1").arg(q.lastError().text());
        return false;
    }
    qint64 ftsCount = -1;
    qint64 activeCount = -2;
    if (!q.exec("SELECT count(*) FROM local_fts") || !q.next()) {
        if (errOut)
            *errOut = QStringLiteral("Failed counting local_fts rows");
        return false;
    }
    ftsCount = q.value(0).toLongLong();
    if (!q.exec("SELECT count(*) FROM local_entries WHERE active = 1") || !q.next()) {
        if (errOut)
            *errOut = QStringLiteral("Failed counting active local_entries rows");
        return false;
    }
    activeCount = q.value(0).toLongLong();
    if (ftsCount != activeCount) {
        if (errOut)
            *errOut = QStringLiteral("local_fts row count does not match active local_entries");
        return false;
    }
    if (!q.exec("SELECT 1 FROM local_entries e LEFT JOIN local_fts f "
                "ON f.rowid = e.rowid AND f.entry_id = e.id "
                "WHERE e.active = 1 AND f.rowid IS NULL LIMIT 1")) {
        if (errOut)
            *errOut = QStringLiteral("Failed checking local_fts rowid alignment: %1").arg(q.lastError().text());
        return false;
    }
    if (q.next()) {
        if (errOut)
            *errOut = QStringLiteral("local_fts missing rowid match for active entry");
        return false;
    }
    if (!q.exec("SELECT rowid, id, title, COALESCE(summary,''), COALESCE(supersedes,''), COALESCE(tags,''), body "
                "FROM local_entries WHERE active = 1 "
                "EXCEPT "
                "SELECT rowid, entry_id, COALESCE(title,''), COALESCE(summary,''), COALESCE(supersedes,''), COALESCE(tags,''), COALESCE(body,'') "
                "FROM local_fts LIMIT 1")) {
        if (errOut)
            *errOut = QStringLiteral("Failed verifying local_fts forward content parity: %1").arg(q.lastError().text());
        return false;
    }
    if (q.next()) {
        if (errOut)
            *errOut = QStringLiteral("local_fts content is out of sync with local_entries");
        return false;
    }
    if (!q.exec("SELECT rowid, entry_id, COALESCE(title,''), COALESCE(summary,''), COALESCE(supersedes,''), COALESCE(tags,''), COALESCE(body,'') "
                "FROM local_fts "
                "EXCEPT "
                "SELECT rowid, id, title, COALESCE(summary,''), COALESCE(supersedes,''), COALESCE(tags,''), body "
                "FROM local_entries WHERE active = 1 LIMIT 1")) {
        if (errOut)
            *errOut = QStringLiteral("Failed verifying local_fts reverse content parity: %1").arg(q.lastError().text());
        return false;
    }
    if (q.next()) {
        if (errOut)
            *errOut = QStringLiteral("local_fts contains orphaned or stale content");
        return false;
    }
    return true;
}

}  // namespace

Backend::Backend(const QString &registryPath, QObject *parent, bool autoDiscover, const QString &initialPackId)
    : QObject(parent),
      m_registryPath(registryPath.isEmpty() ? defaultRegistryPath() : registryPath),
      m_autoDiscover(autoDiscover && !qEnvironmentVariableIsSet("OPINIONATED_DISABLE_AUTODISCOVER")) {
    const int seq = g_connSeq.fetch_add(1);
    m_regConnName = QStringLiteral("opinionated_reg_%1").arg(seq);
    m_upConnName = QStringLiteral("opinionated_up_%1").arg(seq);
    m_locConnName = QStringLiteral("opinionated_loc_%1").arg(seq);

    m_procTimeout.setSingleShot(true);
    m_procTimeout.setInterval(kProcTimeoutMs);
    connect(&m_procTimeout, &QTimer::timeout, this, [this] {
        if (m_proc.state() != QProcess::NotRunning) {
            if (m_procReloadUpstream) {
                invalidateUpdateCacheForPackAndCheckout(m_procPackId, m_procPackRecord.repoDir);
            } else if (m_procParseStatusJson && !m_procPackId.isEmpty()) {
                m_cachedUpdateByPack.remove(m_procPackId);
                m_cachedUpstreamGenByPack.remove(m_procPackId);
                m_cachedUpdateRepoDirByPack.remove(m_procPackId);
            }
            appendLog(QStringLiteral("%1 timed out after %2s; terminating process.")
                          .arg(m_busyAction)
                          .arg(kProcTimeoutMs / 1000));
            setLastError(QStringLiteral("%1 timed out").arg(m_busyAction));
            m_proc.kill();
        }
    });

    connect(&m_proc, &QProcess::readyReadStandardOutput, this, [this] {
        const QByteArray chunk = m_proc.readAllStandardOutput();
        if (!m_procStdoutTruncated) {
            const int remaining = kMaxProcStdoutBytes - m_procStdout.size();
            if (remaining > 0) {
                m_procStdout.append(chunk.left(remaining));
            }
            if (chunk.size() > remaining) {
                m_procStdoutTruncated = true;
                appendLog(QStringLiteral("Process stdout truncated at %1 bytes.").arg(kMaxProcStdoutBytes));
            }
        }
        if (!m_procParseStatusJson)
            appendLog(QString::fromUtf8(chunk).trimmed());
    });
    connect(&m_proc, &QProcess::readyReadStandardError, this, [this] {
        const QByteArray chunk = m_proc.readAllStandardError();
        appendLog(QString::fromUtf8(chunk.left(65536)).trimmed());
    });
    connect(&m_proc, &QProcess::errorOccurred, this, [this](QProcess::ProcessError err) {
        if (err == QProcess::FailedToStart) {
            m_procTimeout.stop();
            const QString failedAction = m_busyAction;
            const QString failedPackId = m_procPackId;
            const QString failedRepoDir = m_procPackRecord.repoDir;
            const bool failedParseJson = m_procParseStatusJson;
            const bool failedReloadUp = m_procReloadUpstream;
            m_procStdout.clear();
            m_procStdoutTruncated = false;
            m_procPackId.clear();
            m_procUpstreamDb.clear();
            m_procLocalDb.clear();
            m_procPackRecord = PackRecord{};
            m_procUpstreamGen.clear();
            m_procParseStatusJson = false;
            m_procReloadUpstream = false;
            m_procReloadLocal = false;
            m_procLocker.reset();
            m_busy = false;
            m_busyAction.clear();
            emit busyChanged();

            if (failedReloadUp) {
                invalidateUpdateCacheForPackAndCheckout(failedPackId, failedRepoDir);
                if (!m_activePackId.isEmpty() && !m_cachedUpdateByPack.contains(m_activePackId))
                    computeStatus();
            } else if (failedParseJson && !failedPackId.isEmpty()) {
                m_cachedUpdateByPack.remove(failedPackId);
                m_cachedUpstreamGenByPack.remove(failedPackId);
                m_cachedUpdateRepoDirByPack.remove(failedPackId);
                if (failedPackId == m_activePackId)
                    computeStatus();
            }

            const QString errMsg = QStringLiteral("%1 failed to start: %2").arg(failedAction, m_proc.errorString());
            appendLog(errMsg);
            setLastError(errMsg);
            setNotice(QStringLiteral("%1 failed to start").arg(failedAction));
        }
    });
    connect(&m_proc, qOverload<int, QProcess::ExitStatus>(&QProcess::finished), this,
            [this](int code, QProcess::ExitStatus status) {
                m_procTimeout.stop();
                const bool ok = (status == QProcess::NormalExit && code == 0);
                const QString finishedAction = m_busyAction;
                const QString finishedPackId = m_procPackId;
                const PackRecord finishedPackRecord = m_procPackRecord;
                const QString finishedUpGen = m_procUpstreamGen;
                const bool parseJson = m_procParseStatusJson;
                const bool reloadUp = m_procReloadUpstream;
                const bool reloadLoc = m_procReloadLocal;
                const QByteArray captured = m_procStdout;
                const bool truncated = m_procStdoutTruncated;

                m_procStdout.clear();
                m_procStdoutTruncated = false;
                m_procPackId.clear();
                m_procUpstreamDb.clear();
                m_procLocalDb.clear();
                m_procPackRecord = PackRecord{};
                m_procUpstreamGen.clear();
                m_procParseStatusJson = false;
                m_procReloadUpstream = false;
                m_procReloadLocal = false;
                m_procLocker.reset();
                m_busy = false;
                m_busyAction.clear();
                emit busyChanged();

                if (parseJson && ok) {
                    if (truncated) {
                        if (!finishedPackId.isEmpty()) {
                            m_cachedUpdateByPack.remove(finishedPackId);
                            m_cachedUpstreamGenByPack.remove(finishedPackId);
                            m_cachedUpdateRepoDirByPack.remove(finishedPackId);
                        }
                        applyPostProcessRegistryReload(finishedPackRecord, finishedUpGen,
                                                       reloadUp, reloadLoc, false, QVariantMap{}, QString());
                        const QString errMsg = QStringLiteral("%1 output exceeded capture limit and was truncated").arg(finishedAction);
                        appendLog(errMsg + QLatin1Char('.'));
                        setLastError(errMsg);
                        setNotice(QStringLiteral("%1 output truncated").arg(finishedAction));
                    } else {
                        const QJsonDocument doc = QJsonDocument::fromJson(captured);
                        const QJsonObject rootObj = doc.isObject() ? doc.object() : QJsonObject();
                        const QJsonValue updVal = rootObj.value(QStringLiteral("update"));
                        static const QSet<QString> kValidUpdateStates = {
                            QStringLiteral("up-to-date"),
                            QStringLiteral("update-available"),
                            QStringLiteral("rebuild-needed"),
                            QStringLiteral("no-upstream-repo"),
                            QStringLiteral("check-failed"),
                            QStringLiteral("unknown"),
                            QStringLiteral("unchecked"),
                        };
                        const QJsonObject updObj = updVal.isObject() ? updVal.toObject() : QJsonObject();
                        const QString rawState = updVal.isObject()
                            ? updObj.value(QStringLiteral("state")).toString().trimmed()
                            : QString();
                        const bool validRepoType = !updObj.contains(QStringLiteral("upstream_repo"))
                            || updObj.value(QStringLiteral("upstream_repo")).isString();
                        const bool validRepoDirType = !updObj.contains(QStringLiteral("repo_dir"))
                            || updObj.value(QStringLiteral("repo_dir")).isString();
                        if (doc.isObject() && updVal.isObject() && validRepoType && validRepoDirType && kValidUpdateStates.contains(rawState)) {
                            const QString regRepo = finishedPackRecord.upstreamRepo.trimmed();
                            const QString updRepo = updObj.value(QStringLiteral("upstream_repo")).toString().trimmed();
                            const QString regRepoDir = finishedPackRecord.repoDir.trimmed();
                            const QString updRepoDir = updObj.value(QStringLiteral("repo_dir")).toString().trimmed();
                            QString resolvedRepoDir;
                            bool repoMfInvalid = false;
                            bool repoGitTimedOut = false;
                            bool repoUnresolved = false;
                            QString effPackRoot = finishedPackRecord.packRoot.trimmed();
                            if (effPackRoot.isEmpty() && !finishedPackRecord.upstreamDb.isEmpty())
                                effPackRoot = recoverRenderedPackRoot(finishedPackRecord.upstreamDb);
                            if (!effPackRoot.isEmpty() || !finishedPackRecord.cliPath.trimmed().isEmpty()) {
                                resolvedRepoDir = detectSourceRepoDirForPack(
                                    effPackRoot, finishedPackRecord.cliPath,
                                    &repoMfInvalid, &repoGitTimedOut, &repoUnresolved, true);
                            }
                            const QString expectedRepoDir = !regRepoDir.isEmpty() ? regRepoDir : resolvedRepoDir;
                            const bool repoVerifyFailed = repoMfInvalid || repoGitTimedOut || repoUnresolved;
                            const bool repoMismatch = (updRepo != regRepo);
                            const bool repoDirMismatch = repoVerifyFailed
                                || (!expectedRepoDir.isEmpty()
                                    && (updRepoDir.isEmpty()
                                        || canonicalPathForCompare(updRepoDir) != canonicalPathForCompare(expectedRepoDir)))
                                || (expectedRepoDir.isEmpty() && !updRepoDir.isEmpty());
                            if (repoMismatch || repoDirMismatch) {
                                if (!finishedPackId.isEmpty()) {
                                    m_cachedUpdateByPack.remove(finishedPackId);
                                    m_cachedUpstreamGenByPack.remove(finishedPackId);
                                    m_cachedUpdateRepoDirByPack.remove(finishedPackId);
                                }
                                applyPostProcessRegistryReload(finishedPackRecord, finishedUpGen,
                                                               reloadUp, reloadLoc, false, QVariantMap{}, QString());
                                const QString errMsg = repoMismatch
                                    ? QStringLiteral("%1 reported upstream_repo '%2' which does not match registered '%3'")
                                          .arg(finishedAction, updRepo, regRepo)
                                    : (repoVerifyFailed
                                           ? QStringLiteral("%1 checkout verification failed while checking repo_dir").arg(finishedAction)
                                           : QStringLiteral("%1 reported repo_dir '%2' which does not match expected '%3'")
                                                 .arg(finishedAction, updRepoDir, expectedRepoDir));
                                appendLog(errMsg + QLatin1Char('.'));
                                setLastError(errMsg);
                                setNotice(repoMismatch
                                              ? QStringLiteral("%1 reported mismatched upstream_repo").arg(finishedAction)
                                              : QStringLiteral("%1 reported mismatched repo_dir").arg(finishedAction));
                            } else {
                                const QVariantMap upd = updObj.toVariantMap();
                                const QString st = rawState;
                                const QString rem = upd.value("remote_head").toString().left(10);
                                appendLog(QStringLiteral("Upstream check (%1): state=%2 remote=%3")
                                              .arg(finishedPackId, st, rem.isEmpty() ? "n/a" : rem));
                                applyPostProcessRegistryReload(finishedPackRecord, finishedUpGen,
                                                               reloadUp, reloadLoc, true, upd, st,
                                                               canonicalPathForCompare(expectedRepoDir));
                            }
                        } else {
                            if (!finishedPackId.isEmpty()) {
                                m_cachedUpdateByPack.remove(finishedPackId);
                                m_cachedUpstreamGenByPack.remove(finishedPackId);
                                m_cachedUpdateRepoDirByPack.remove(finishedPackId);
                            }
                            applyPostProcessRegistryReload(finishedPackRecord, finishedUpGen,
                                                           reloadUp, reloadLoc, false, QVariantMap{}, QString());
                            appendLog(QStringLiteral("%1 produced invalid JSON status output.").arg(finishedAction));
                            setLastError(QStringLiteral("%1 produced invalid JSON status output").arg(finishedAction));
                            setNotice(QStringLiteral("%1 returned invalid JSON status").arg(finishedAction));
                        }
                    }
                } else {
                    appendLog(ok ? QStringLiteral("%1 finished cleanly.").arg(finishedAction)
                                 : QStringLiteral("%1 failed (exit %2).").arg(finishedAction).arg(code));
                    if (!reloadUp && parseJson && !ok && !finishedPackId.isEmpty()) {
                        m_cachedUpdateByPack.remove(finishedPackId);
                        m_cachedUpstreamGenByPack.remove(finishedPackId);
                        m_cachedUpdateRepoDirByPack.remove(finishedPackId);
                    }
                    applyPostProcessRegistryReload(finishedPackRecord, finishedUpGen,
                                                   reloadUp, reloadLoc, false, QVariantMap{}, QString());

                    if (!ok) {
                        const QString errMsg = QStringLiteral("%1 failed (exit %2)").arg(finishedAction).arg(code);
                        setLastError(errMsg);
                        setNotice(errMsg);
                    } else if (!m_pendingActivePackReload) {
                        setLastError({});
                        setNotice(QStringLiteral("%1 complete").arg(finishedAction));
                    }
                }
            });

    m_auditTimeout.setSingleShot(true);
    m_auditTimeout.setInterval(kProcTimeoutMs);
    m_auditKillTimer.setSingleShot(true);
    m_auditKillTimer.setInterval(5000);
    connect(&m_auditKillTimer, &QTimer::timeout, this, [this] {
        if (m_auditProc.state() != QProcess::NotRunning)
            m_auditProc.kill();
    });
    connect(&m_auditTimeout, &QTimer::timeout, this, [this] {
        if (m_auditProc.state() != QProcess::NotRunning) {
            setAuditError(QStringLiteral("%1 timed out after %2s").arg(m_auditBusyAction).arg(kProcTimeoutMs / 1000));
            appendLog(m_auditError);
            m_auditProc.terminate();
            m_auditKillTimer.start();
        }
    });

    connect(&m_auditProc, &QProcess::readyReadStandardOutput, this, [this] {
        const QByteArray chunk = m_auditProc.readAllStandardOutput();
        if (!m_auditStdoutTruncated) {
            const int remaining = kMaxAuditStdoutBytes - m_auditStdout.size();
            if (remaining > 0)
                m_auditStdout.append(chunk.left(remaining));
            if (chunk.size() > remaining)
                m_auditStdoutTruncated = true;
        }
    });
    connect(&m_auditProc, &QProcess::readyReadStandardError, this, [this] {
        const QByteArray chunk = m_auditProc.readAllStandardError();
        const int remaining = kMaxAuditStderrBytes - m_auditStderr.size();
        if (remaining > 0)
            m_auditStderr.append(chunk.left(remaining));
    });
    connect(&m_auditProc, &QProcess::errorOccurred, this, [this](QProcess::ProcessError err) {
        if (err == QProcess::FailedToStart) {
            m_auditTimeout.stop();
            m_auditKillTimer.stop();
            const QString failedAction = m_auditBusyAction;
            m_auditOp = AuditOp::None;
            m_auditTargetPackId.clear();
            m_auditTargetManifest.clear();
            m_pendingImportPreviewParams.clear();
            m_auditStdout.clear();
            m_auditStdoutTruncated = false;
            m_auditStderr.clear();
            m_auditLocker.reset();
            m_auditBusy = false;
            m_auditBusyAction.clear();
            emit auditBusyChanged();

            const QString errMsg = QStringLiteral("%1 failed to start: %2").arg(failedAction, m_auditProc.errorString());
            appendLog(errMsg);
            setAuditError(errMsg);
            setLastError(errMsg);
            setNotice(QStringLiteral("%1 failed to start").arg(failedAction));
        }
    });
    connect(&m_auditProc, qOverload<int, QProcess::ExitStatus>(&QProcess::finished), this,
            [this](int code, QProcess::ExitStatus status) {
                m_auditTimeout.stop();
                m_auditKillTimer.stop();
                const AuditOp op = m_auditOp;
                const QString action = m_auditBusyAction;
                const QString targetPackId = m_auditTargetPackId;
                const QString targetManifest = m_auditTargetManifest;
                const QByteArray stdoutData = m_auditStdout;
                const bool stdoutTruncated = m_auditStdoutTruncated;
                const QByteArray stderrData = m_auditStderr;

                m_auditOp = AuditOp::None;
                m_auditTargetPackId.clear();
                m_auditTargetManifest.clear();
                m_auditStdout.clear();
                m_auditStdoutTruncated = false;
                m_auditStderr.clear();
                m_auditLocker.reset();
                m_auditBusy = false;
                m_auditBusyAction.clear();
                emit auditBusyChanged();

                const QVariantMap previewParams = m_pendingImportPreviewParams;
                m_pendingImportPreviewParams.clear();
                handleAuditProcessFinished(op, action, code, status, stdoutData, stdoutTruncated,
                                           stderrData, targetPackId, targetManifest, previewParams);
            });

    if (!initRegistry()) {
        computeStatus();
        return;
    }
    if (m_autoDiscover)
        seedDefaultPackIfEmpty();
    loadPacksFromRegistry();
    if (!initialPackId.isEmpty()) {
        if (!selectPack(initialPackId))
            computeStatus();
    } else if (!m_packRecords.isEmpty()) {
        selectPack(m_packRecords.first().id);
    } else {
        computeStatus();
    }
}

void Backend::applyPostProcessRegistryReload(const PackRecord &finishedPackRecord, const QString &finishedUpGen,
                                             bool reloadUp, bool reloadLoc,
                                             bool checkOnly, const QVariantMap &upd, const QString &updState,
                                             const QString &verifiedRepoDir) {
    const QString finishedPackId = finishedPackRecord.id;
    const QString finishedUpDb = finishedPackRecord.upstreamDb;
    loadPacksFromRegistry();
    PackRecord reloadedFinished;
    PackRecord reloadedActive;
    for (const PackRecord &rec : m_packRecords) {
        if (rec.id == finishedPackId)
            reloadedFinished = rec;
        if (rec.id == m_activePackId)
            reloadedActive = rec;
    }
    const bool finishedRegMatches = !reloadedFinished.id.isEmpty()
        && packRegistrationsEqual(reloadedFinished, finishedPackRecord);

    auto effectiveRepoForRecord = [&](const PackRecord &rec) -> QString {
        if (rec.id.isEmpty())
            return {};
        const QString regRepo = rec.repoDir.trimmed();
        if (!regRepo.isEmpty())
            return canonicalPathForCompare(regRepo);
        const QString cached = m_cachedUpdateRepoDirByPack.value(rec.id);
        if (!cached.isEmpty())
            return cached;
        QString effRoot = rec.packRoot.trimmed();
        if (effRoot.isEmpty() && !rec.upstreamDb.isEmpty())
            effRoot = recoverRenderedPackRoot(rec.upstreamDb);
        if (!effRoot.isEmpty() || !rec.cliPath.trimmed().isEmpty()) {
            const QString resolved = detectSourceRepoDirForPack(effRoot, rec.cliPath, nullptr, nullptr, nullptr, true);
            if (!resolved.isEmpty())
                return canonicalPathForCompare(resolved);
        }
        return {};
    };
    const QString finishedEffectiveRepo = effectiveRepoForRecord(finishedPackRecord);
    const QString activeEffectiveRepo = effectiveRepoForRecord(m_activePack);

    if (!finishedRegMatches && !finishedPackId.isEmpty()) {
        m_cachedUpdateByPack.remove(finishedPackId);
        m_cachedUpstreamGenByPack.remove(finishedPackId);
        m_cachedUpdateRepoDirByPack.remove(finishedPackId);
    }
    if (reloadUp) {
        invalidateUpdateCacheForPackAndCheckout(
            finishedPackId,
            !finishedEffectiveRepo.isEmpty() ? finishedEffectiveRepo : finishedPackRecord.repoDir);
    }

    const QString curGen = upstreamFileGeneration(finishedUpDb);
    const bool upGenMatches = !finishedUpGen.isEmpty() && curGen == finishedUpGen;
    if (checkOnly && finishedRegMatches && !finishedPackId.isEmpty() && !reloadUp) {
        if (upGenMatches) {
            m_cachedUpdateByPack.insert(finishedPackId, upd);
            m_cachedUpstreamGenByPack.insert(finishedPackId, curGen);
            m_cachedUpdateRepoDirByPack.insert(finishedPackId, verifiedRepoDir);
        } else {
            m_cachedUpdateByPack.remove(finishedPackId);
            m_cachedUpstreamGenByPack.remove(finishedPackId);
            m_cachedUpdateRepoDirByPack.remove(finishedPackId);
        }
    }

    const auto localIdentityChangedWhileDirty = [this]() -> bool {
        if (!m_editorDirty || m_activePack.localDb.isEmpty())
            return false;
        const QFileInfo locFi(m_activePack.localDb);
        if (!m_localOpen)
            return locFi.exists();
        if (m_localConnDevIno.second == 0)
            return true;
        struct stat st {};
        const QByteArray encodedLoc = QFile::encodeName(m_activePack.localDb);
        if (::lstat(encodedLoc.constData(), &st) != 0 || !S_ISREG(st.st_mode))
            return true;
        return static_cast<quint64>(st.st_dev) != m_localConnDevIno.first
            || static_cast<quint64>(st.st_ino) != m_localConnDevIno.second;
    };

    if (!m_activePackId.isEmpty()) {
        const bool activeRegMatches = !reloadedActive.id.isEmpty()
            && packRegistrationsEqual(reloadedActive, m_activePack);
        const bool activeDbPathsMatch = !reloadedActive.id.isEmpty()
            && reloadedActive.upstreamDb == m_activePack.upstreamDb
            && reloadedActive.localDb == m_activePack.localDb;
        const bool activeNeedsReload = !activeRegMatches
            || (finishedPackId == m_activePackId && (reloadUp || reloadLoc));
        if (activeNeedsReload) {
            if (m_editorDirty && (!activeDbPathsMatch || localIdentityChangedWhileDirty())) {
                m_pendingActivePackReload = true;
                if (reloadedActive.id.isEmpty()) {
                    m_activePack.cliPath.clear();
                    m_activePack.packRoot.clear();
                    m_activePack.packRootExplicit = false;
                    m_activePack.repoDir.clear();
                    m_activePack.upstreamRepo.clear();
                    m_activePack.expectedRouters.clear();
                } else {
                    m_activePack.name = reloadedActive.name;
                    m_activePackName = reloadedActive.name;
                    m_activePack.description = reloadedActive.description;
                    m_activePack.cliPath = reloadedActive.cliPath;
                    m_activePack.packRoot = reloadedActive.packRoot;
                    m_activePack.packRootExplicit = reloadedActive.packRootExplicit;
                    m_activePack.repoDir = reloadedActive.repoDir;
                    m_activePack.upstreamRepo = reloadedActive.upstreamRepo;
                    m_activePack.expectedRouters = reloadedActive.expectedRouters;
                }
                emit activePackChanged();
                setNotice(QStringLiteral("Pack registration or local database changed externally; save or discard edits to reload."));
                return;
            }
            if (m_editorDirty) {
                m_activePack = reloadedActive;
                m_activePackName = reloadedActive.name;
                if (finishedPackId == m_activePackId && (reloadUp || reloadLoc))
                    m_pendingActivePackReload = true;
                emit activePackChanged();
                if (checkOnly && finishedPackId == m_activePackId && !finishedRegMatches) {
                    setNotice(QStringLiteral("Pack %1 registration changed during update check; reloaded active pack").arg(finishedPackId));
                    computeStatus();
                } else {
                    computeStatus(m_cachedUpdateByPack.value(m_activePackId));
                }
                return;
            }
            if (reloadedActive.id.isEmpty()) {
                if (!m_packRecords.isEmpty()) {
                    selectPack(m_packRecords.first().id);
                } else {
                    clearActivePackState();
                    m_activePackId.clear();
                    m_activePackName.clear();
                    m_activePack = PackRecord{};
                    m_upstreamItems.clear();
                    m_localItems.clear();
                    m_selectedUpstream.clear();
                    m_selectedLocal.clear();
                    emit activePackChanged();
                    emit upstreamListChanged();
                    emit selectedUpstreamChanged();
                    emit localListChanged();
                    emit selectedLocalChanged();
                    computeStatus();
                }
                return;
            }
            const bool packPropsChanged = (m_activePack.name != reloadedActive.name
                                           || m_activePack.upstreamDb != reloadedActive.upstreamDb
                                           || m_activePack.localDb != reloadedActive.localDb
                                           || m_activePack.cliPath != reloadedActive.cliPath
                                           || m_activePack.packRoot != reloadedActive.packRoot
                                           || m_activePack.repoDir != reloadedActive.repoDir
                                           || m_activePack.upstreamRepo != reloadedActive.upstreamRepo
                                           || m_activePack.expectedRouters != reloadedActive.expectedRouters);
            m_activePack = reloadedActive;
            m_activePackName = reloadedActive.name;
            const bool prevHasProblems = m_hasProblems;
            const bool prevHasSkills = m_hasSkills;
            const bool prevHasAssets = m_hasAssets;
            const QVariantList prevCategories = m_upstreamCategories;
            openActivePackDatabases();
            syncUpstreamFiltersAndNotify(prevHasProblems, prevHasSkills, prevHasAssets, prevCategories, packPropsChanged);
            reloadLocalList();
            loadSelectedLocalDetail();
            if (checkOnly && finishedPackId == m_activePackId) {
                setNotice(QStringLiteral("Pack %1 registration changed during update check; reloaded active pack").arg(finishedPackId));
                computeStatus();
            } else {
                computeStatus(m_cachedUpdateByPack.value(m_activePackId));
            }
            return;
        }
    }

    const bool activeSharesRebuiltCheckout = reloadUp
        && !m_activePack.id.isEmpty()
        && !finishedEffectiveRepo.isEmpty()
        && !activeEffectiveRepo.isEmpty()
        && activeEffectiveRepo == finishedEffectiveRepo;

    if (!checkOnly) {
        if (finishedPackId == m_activePackId || activeSharesRebuiltCheckout)
            computeStatus(m_cachedUpdateByPack.value(m_activePackId));
    } else {
        if (!finishedRegMatches) {
            setNotice(QStringLiteral("Pack %1 registration changed during update check; discarded stale status").arg(finishedPackId));
        } else if (!upGenMatches) {
            setNotice(QStringLiteral("Pack %1 upstream.db changed during update check; discarded stale status").arg(finishedPackId));
            if (finishedPackId == m_activePackId && !m_pendingActivePackReload)
                computeStatus(QVariantMap{});
        } else {
            setLastError({});
            if (finishedPackId == m_activePackId && !m_pendingActivePackReload) {
                computeStatus(upd);
                setNotice(QStringLiteral("Upstream status: %1").arg(updState));
            } else {
                setNotice(QStringLiteral("Upstream status for %1: %2").arg(finishedPackId, updState));
            }
        }
    }
}

void Backend::setEditorDirty(bool dirty) {
    if (m_editorDirty == dirty)
        return;
    m_editorDirty = dirty;
    emit editorDirtyChanged();
    if (!m_editorDirty && m_pendingActivePackReload)
        flushPendingPackReload();
}

bool Backend::flushPendingPackReload() {
    if (m_editorDirty || !m_pendingActivePackReload)
        return false;
    m_pendingActivePackReload = false;
    refreshAll();
    emit activePackChanged();
    return true;
}

Backend::~Backend() {
    if (m_proc.state() != QProcess::NotRunning) {
        m_proc.kill();
        m_proc.waitForFinished(1000);
    }
    if (m_auditProc.state() != QProcess::NotRunning) {
        m_auditTimeout.stop();
        m_auditKillTimer.stop();
        m_auditProc.terminate();
        if (!m_auditProc.waitForFinished(3000)) {
            m_auditProc.kill();
            m_auditProc.waitForFinished(1000);
        }
    }
    closeActivePackDatabases();
    if (QSqlDatabase::contains(m_regConnName))
        QSqlDatabase::removeDatabase(m_regConnName);
}

void Backend::setFailProcFdCountdownForTest(int count) {
    t_failProcFdCountdown = count;
}

void Backend::setForceGitTopDirTimeoutForTest(bool force) {
    t_forceGitTopDirTimeout = force;
}

void Backend::setBeforeLocalLockAcquireHookForTest(std::function<void()> hook) {
    t_beforeLocalLockAcquireHook = std::move(hook);
}

void Backend::setBeforeLocalSaveLockHookForTest(std::function<void()> hook) {
    t_beforeLocalSaveLockHook = std::move(hook);
}

void Backend::setBeforeMaintenanceLockAcquireHookForTest(std::function<void()> hook) {
    t_beforeMaintenanceLockAcquireHook = std::move(hook);
}

void Backend::setBeforeMaintenanceLaunchHookForTest(std::function<void()> hook) {
    t_beforeMaintenanceLaunchHook = std::move(hook);
}

void Backend::setAfterMaintenanceProcStartHookForTest(std::function<void()> hook) {
    t_afterMaintenanceProcStartHook = std::move(hook);
}

void Backend::setBeforeRemovePackLockAcquireHookForTest(std::function<void()> hook) {
    t_beforeRemovePackLockAcquireHook = std::move(hook);
}

bool Backend::packRegistrationsEqual(const PackRecord &a, const PackRecord &b) {
    return a.id == b.id
        && a.name == b.name
        && a.description == b.description
        && a.upstreamDb == b.upstreamDb
        && a.localDb == b.localDb
        && a.cliPath == b.cliPath
        && a.packRoot == b.packRoot
        && a.repoDir == b.repoDir
        && a.upstreamRepo == b.upstreamRepo
        && a.expectedRouters == b.expectedRouters
        && a.packRootExplicit == b.packRootExplicit;
}

bool Backend::initRegistry() {
    m_regSidecarDevInos.clear();
    m_regConnDevIno = qMakePair<quint64, quint64>(0, 0);
    const QString absReg = absoluteNormalizedPath(m_registryPath);
    const QString envOpLoc = qEnvironmentVariable("OPINIONATED_LOCAL_DIR");
    const QString envTdLoc = qEnvironmentVariable("TDOS_LOCAL_DIR");
    for (const QString &up : collectDiscoverableUpstreamPaths()) {
        if (dbPathsAlias(absReg, up, DbFamilyRole::Registry, DbFamilyRole::Upstream)) {
            const QString err = QStringLiteral("Refusing registry.db aliased with pack upstream database path");
            setLastError(err);
            setNotice(err);
            return false;
        }
    }
    if ((!envOpLoc.isEmpty() && dbPathsAlias(absReg, envOpLoc + "/local.db", DbFamilyRole::Registry, DbFamilyRole::Local))
        || (!envTdLoc.isEmpty() && dbPathsAlias(absReg, envTdLoc + "/local.db", DbFamilyRole::Registry, DbFamilyRole::Local))) {
        const QString err = QStringLiteral("Refusing registry.db aliased with pack local database path");
        setLastError(err);
        setNotice(err);
        return false;
    }

    QString err;
    AdvisoryFileLock regLock;
    if (!regLock.lockForRegistry(absReg, &err)) {
        setLastError(err);
        setNotice(err);
        return false;
    }
    const QString regDirPath = QFileInfo(absReg).path();
    const QString regFileName = QFileInfo(absReg).fileName();
    SafeDirHandle regDir;
    if (!regDir.open(regDirPath, &err)) {
        setLastError(err);
        setNotice(err);
        return false;
    }
    const uint sidecarMask = snapshotSidecarMask(absReg);
    bool existedNonempty = false;
    struct stat stOpen {};
    if (!regDir.openOrCreateDbFile(regFileName, &existedNonempty, &stOpen, &err)) {
        setLastError(err);
        setNotice(err);
        return false;
    }

    // Core F30: inspect non-empty existing registry.db BEFORE WAL or CREATE TABLE.
    if (existedNonempty) {
        const QString inspName = QStringLiteral("opinionated_reg_insp_%1").arg(g_connSeq.fetch_add(1));
        bool inspOk = false;
        QString inspErr;
        {
            QSqlDatabase inspDb = QSqlDatabase::addDatabase("QSQLITE", inspName);
            inspDb.setDatabaseName(absReg);
            inspDb.setConnectOptions("QSQLITE_OPEN_READONLY");
            if (!inspDb.open()) {
                inspErr = QStringLiteral("Failed opening registry.db for inspection: %1").arg(inspDb.lastError().text());
            } else {
                inspOk = true;
                QSqlQuery iq(inspDb);
                if (!iq.exec("SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view', 'index', 'trigger')")) {
                    inspErr = QStringLiteral("Failed reading registry.db sqlite_master");
                    inspOk = false;
                }
                bool hasMasterRows = false;
                bool hasPacks = false;
                while (inspOk && iq.next()) {
                    hasMasterRows = true;
                    const QString tname = iq.value(0).toString();
                    const QString ttype = iq.value(1).toString();
                    if (ttype == QStringLiteral("view") || ttype == QStringLiteral("trigger")) {
                        inspErr = QStringLiteral("Refusing registry.db with unexpected %1 '%2'").arg(ttype, tname);
                        inspOk = false;
                        break;
                    }
                    if (ttype == QStringLiteral("index")) {
                        if (!tname.startsWith(QStringLiteral("sqlite_autoindex_packs_"))) {
                            inspErr = QStringLiteral("Refusing registry.db with unexpected index '%1'").arg(tname);
                            inspOk = false;
                            break;
                        }
                        continue;
                    }
                    if (tname == QStringLiteral("packs")) {
                        hasPacks = true;
                    } else if (tname != QStringLiteral("sqlite_sequence")
                               && tname != QStringLiteral("sqlite_stat1")
                               && tname != QStringLiteral("sqlite_stat2")
                               && tname != QStringLiteral("sqlite_stat3")
                               && tname != QStringLiteral("sqlite_stat4")) {
                        inspErr = QStringLiteral("Refusing incompatible registry.db containing table '%1'").arg(tname);
                        inspOk = false;
                        break;
                    }
                }
                // UI G13: Reject any non-empty DB (e.g. ANALYZE sqlite_stat1) lacking a packs table.
                if (inspOk && hasMasterRows && !hasPacks) {
                    inspErr = QStringLiteral("Refusing registry.db missing packs table");
                    inspOk = false;
                }
                if (inspOk && hasPacks) {
                    static const QSet<QString> baseRegCols = {
                        QStringLiteral("id"), QStringLiteral("name"), QStringLiteral("description"),
                        QStringLiteral("upstream_db"), QStringLiteral("local_db"), QStringLiteral("cli_path"),
                        QStringLiteral("repo_dir"), QStringLiteral("upstream_repo"),
                        QStringLiteral("expected_routers"), QStringLiteral("updated_at"),
                    };
                    static const QSet<QString> allowedRegCols = {
                        QStringLiteral("id"), QStringLiteral("name"), QStringLiteral("description"),
                        QStringLiteral("upstream_db"), QStringLiteral("local_db"), QStringLiteral("cli_path"),
                        QStringLiteral("pack_root"), QStringLiteral("repo_dir"), QStringLiteral("upstream_repo"),
                        QStringLiteral("expected_routers"), QStringLiteral("updated_at"),
                    };
                    QSet<QString> actualCols;
                    QStringList pkCols;
                    if (!iq.exec("PRAGMA table_info(packs)")) {
                        inspErr = QStringLiteral("Failed inspecting registry packs table");
                        inspOk = false;
                    }
                    while (inspOk && iq.next()) {
                        const QString col = iq.value(1).toString();
                        actualCols.insert(col);
                        if (!allowedRegCols.contains(col)) {
                            inspErr = QStringLiteral("Unexpected column in registry packs table: %1").arg(col);
                            inspOk = false;
                            break;
                        }
                        if (iq.value(5).toInt() > 0)
                            pkCols << col;
                    }
                    if (inspOk && (!actualCols.contains(baseRegCols) || pkCols != QStringList{QStringLiteral("id")})) {
                        inspErr = QStringLiteral("Invalid registry packs table schema");
                        inspOk = false;
                    }
                }
                inspDb.close();
            }
        }
        QSqlDatabase::removeDatabase(inspName);
        if (!inspOk) {
            setLastError(inspErr);
            setNotice(inspErr);
            return false;
        }
    }

    bool beforeSnapOk = false;
    const QHash<int, ProcFdInfo> beforeRegFds = snapshotProcSelfFds(&beforeSnapOk);
    bool initOk = false;
    auto cleanupRegOnFail = qScopeGuard([&] {
        if (initOk)
            return;
        m_regConnDevIno = qMakePair<quint64, quint64>(0, 0);
        m_regSidecarDevInos.clear();
        if (QSqlDatabase::contains(m_regConnName)) {
            {
                QSqlDatabase cdb = QSqlDatabase::database(m_regConnName, false);
                if (cdb.isOpen())
                    cdb.close();
            }
            QSqlDatabase::removeDatabase(m_regConnName);
        }
    });
    QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", m_regConnName);
    db.setDatabaseName(absReg);
    if (!db.open()) {
        const QString openErr = QStringLiteral("Failed to open registry.db: %1").arg(db.lastError().text());
        setLastError(openErr);
        setNotice(openErr);
        return false;
    }
    QSqlQuery q(db);
    if (!q.exec("PRAGMA schema_version")) {
        const QString sErr = QStringLiteral("Failed probing registry.db schema_version: %1").arg(q.lastError().text());
        db.close();
        setLastError(sErr);
        setNotice(sErr);
        return false;
    }
    bool afterSnapOk = false;
    const QHash<int, ProcFdInfo> afterRegFds = snapshotProcSelfFds(&afterSnapOk);
    if (!beforeSnapOk || !afterSnapOk) {
        const QString fdErr = QStringLiteral("Failed inspecting /proc/self/fd while opening registry.db");
        db.close();
        setLastError(fdErr);
        setNotice(fdErr);
        return false;
    }
    if (!verifyNewSqliteFd(beforeRegFds, afterRegFds, regDir, regFileName, stOpen, nullptr, &err)
        || !regDir.verifyAfterSqliteOpen(db, regFileName, stOpen, &err)) {
        db.close();
        setLastError(err);
        setNotice(err);
        return false;
    }
    if (!q.exec("PRAGMA busy_timeout = 5000")
        || !q.exec("PRAGMA journal_mode = WAL")) {
        const QString pErr = QStringLiteral("Registry pragma error: %1").arg(q.lastError().text());
        setLastError(pErr);
        setNotice(pErr);
        db.close();
        return false;
    }
    if (!tightenNewSidecarPermissions(absReg, sidecarMask, &err)
        || !verifyExistingSqliteFdAlive(regDir, regFileName, stOpen,
                                        qMakePair(static_cast<quint64>(stOpen.st_dev), static_cast<quint64>(stOpen.st_ino)),
                                        &err)) {
        setLastError(err);
        setNotice(err);
        db.close();
        return false;
    }

    if (!q.exec("BEGIN IMMEDIATE")) {
        const QString txErr = QStringLiteral("Registry lock transaction error: %1").arg(q.lastError().text());
        setLastError(txErr);
        setNotice(txErr);
        db.close();
        return false;
    }
    bool committed = false;
    auto rollbackGuard = qScopeGuard([&] {
        if (!committed)
            QSqlQuery(db).exec("ROLLBACK");
    });

    if (!q.exec(
            "CREATE TABLE IF NOT EXISTS packs ("
            "  id TEXT PRIMARY KEY,"
            "  name TEXT NOT NULL,"
            "  description TEXT NOT NULL DEFAULT '',"
            "  upstream_db TEXT NOT NULL,"
            "  local_db TEXT NOT NULL,"
            "  cli_path TEXT NOT NULL DEFAULT '',"
            "  pack_root TEXT NOT NULL DEFAULT '',"
            "  repo_dir TEXT NOT NULL DEFAULT '',"
            "  upstream_repo TEXT NOT NULL DEFAULT '',"
            "  expected_routers TEXT NOT NULL DEFAULT '',"
            "  updated_at TEXT NOT NULL"
            ")")) {
        const QString sErr = QStringLiteral("Registry schema error: %1").arg(q.lastError().text());
        setLastError(sErr);
        setNotice(sErr);
        return false;
    }

    bool hasPackRootCol = false;
    if (!q.exec("PRAGMA table_info(packs)")) {
        const QString iErr = QStringLiteral("Registry inspect error: %1").arg(q.lastError().text());
        setLastError(iErr);
        setNotice(iErr);
        return false;
    }
    while (q.next()) {
        if (q.value(1).toString() == QStringLiteral("pack_root"))
            hasPackRootCol = true;
    }
    if (!hasPackRootCol) {
        if (!q.exec("ALTER TABLE packs ADD COLUMN pack_root TEXT NOT NULL DEFAULT ''")) {
            const QString aErr = QStringLiteral("Registry upgrade error: %1").arg(q.lastError().text());
            setLastError(aErr);
            setNotice(aErr);
            return false;
        }
    }

    if (!q.exec("COMMIT")) {
        const QString cErr = QStringLiteral("Registry commit error: %1").arg(q.lastError().text());
        setLastError(cErr);
        setNotice(cErr);
        return false;
    }
    committed = true;
    if (!tightenNewSidecarPermissions(absReg, sidecarMask, &err)) {
        setLastError(err);
        setNotice(err);
        return false;
    }
    m_regConnDevIno = qMakePair(static_cast<quint64>(stOpen.st_dev), static_cast<quint64>(stOpen.st_ino));
    if (!recordOpenSidecarDevInos(regDir, regFileName, &m_regSidecarDevInos, &err)) {
        setLastError(err);
        setNotice(err);
        return false;
    }
    initOk = true;
    return true;
}

bool Backend::revalidateRegistryConnLocked(QString *errOut) const {
    const QString absReg = absoluteNormalizedPath(m_registryPath);
    if (m_regConnDevIno.second == 0) {
        if (errOut)
            *errOut = QStringLiteral("Registry connection is not bound to a verified file identity");
        return false;
    }
    QString err;
    if (!verifySafeSqliteAndSidecars(absReg, &err)) {
        if (errOut)
            *errOut = err;
        return false;
    }
    SafeDirHandle regDir;
    if (!regDir.open(QFileInfo(absReg).path(), &err)) {
        if (errOut)
            *errOut = err;
        return false;
    }
    struct stat curSt {};
    if (::lstat(absReg.toLocal8Bit().constData(), &curSt) != 0) {
        if (errOut)
            *errOut = QStringLiteral("Cannot stat registry.db: %1").arg(QString::fromLocal8Bit(std::strerror(errno)));
        return false;
    }
    const QString regFileName = QFileInfo(absReg).fileName();
    if (!verifyExistingSqliteFdAlive(regDir, regFileName, curSt, m_regConnDevIno, &err)) {
        if (errOut)
            *errOut = err;
        return false;
    }
    if (!verifyTrackedSidecarDevInos(regDir, regFileName, m_regSidecarDevInos, &err)) {
        if (errOut)
            *errOut = err;
        return false;
    }
    return true;
}

void Backend::seedDefaultPackIfEmpty() {
    if (m_regConnDevIno.second == 0 || !QSqlDatabase::contains(m_regConnName))
        return;
    QSqlDatabase db = QSqlDatabase::database(m_regConnName, false);
    if (!db.isOpen())
        return;
    QSqlQuery countQ(db);
    if (countQ.exec("SELECT count(*) FROM packs") && countQ.next() && countQ.value(0).toInt() > 0)
        return;

    struct CandidateUp {
        QString path;
        QString envLocalDir;
    };
    QList<CandidateUp> candidates;
    if (const QString env = qEnvironmentVariable("OPINIONATED_UPSTREAM_DB"); !env.isEmpty())
        candidates << CandidateUp{env, qEnvironmentVariable("OPINIONATED_LOCAL_DIR")};
    if (const QString env = qEnvironmentVariable("TDOS_UPSTREAM_DB"); !env.isEmpty())
        candidates << CandidateUp{env, qEnvironmentVariable("TDOS_LOCAL_DIR")};

    const QDir skillsRoot(QDir::homePath() + "/.agents/skills");
    if (skillsRoot.exists()) {
        for (const QFileInfo &sd : skillsRoot.entryInfoList(QDir::Dirs | QDir::NoDotAndDotDot, QDir::Name))
            candidates << CandidateUp{sd.absoluteFilePath() + "/data/upstream.db", QString()};
    }

    const QString xdg = qEnvironmentVariable("XDG_DATA_HOME");
    const QString localBase = xdg.isEmpty() ? (QDir::homePath() + "/.local/share") : xdg;

    // F82: Collect rendered pack identity from every alias before canonical deduplication.
    QHash<QString, QString> renderedRootByCanonUp;
    for (const CandidateUp &cand : candidates) {
        if (!QFileInfo::exists(cand.path))
            continue;
        const QString canonUp = QFileInfo(cand.path).canonicalFilePath();
        if (canonUp.isEmpty())
            continue;
        if (renderedRootByCanonUp.value(canonUp).isEmpty()) {
            const QString foundRoot = findRenderedPackRootFromUpstream(cand.path);
            if (!foundRoot.isEmpty())
                renderedRootByCanonUp.insert(canonUp, foundRoot);
        }
    }

    QSet<QString> seenPaths;
    QSet<QString> seenIds;
    for (const CandidateUp &cand : candidates) {
        if (!QFileInfo::exists(cand.path))
            continue;
        const QString canonUp = QFileInfo(cand.path).canonicalFilePath();
        if (canonUp.isEmpty() || seenPaths.contains(canonUp) || !quickCheckDb(canonUp))
            continue;

        // F97 + F160: Validate full schema for rendered packs before deriving or reserving pack_id/seenPaths.
        QString packRoot = renderedRootByCanonUp.value(canonUp);
        if (packRoot.isEmpty())
            packRoot = findRenderedPackRootFromUpstream(cand.path);
        QHash<QString, QString> meta;
        if (!readAndValidateUpstreamMeta(canonUp, &meta, nullptr, !packRoot.isEmpty()))
            continue;
        const QString skillDir = QDir::cleanPath(QFileInfo(canonUp).absolutePath() + "/..");
        const QString cliPath = findPackCliPath(skillDir, meta.value("cli_name"));
        if (packRoot.isEmpty() && !cliPath.isEmpty()
            && !readAndValidateUpstreamMeta(canonUp, &meta, nullptr, true)) {
            continue;
        }
        const QString dirSkillName = QFileInfo(skillDir).fileName();

        QString packId;
        const QString metaPackId = meta.value("pack_id");
        if (!metaPackId.isEmpty()) {
            if (!isValidPackId(metaPackId))
                continue;
            packId = metaPackId;
        } else {
            packId = slugify(meta.value("skill_name", dirSkillName));
            if (packId.size() > 128) {
                packId = packId.left(128);
                while (packId.endsWith('-'))
                    packId.chop(1);
            }
            if (!isValidPackId(packId))
                continue;
        }
        if (seenIds.contains(packId))
            continue;

        QString localDirName = meta.value("local_dir_name").trimmed();
        if (!localDirName.isEmpty()) {
            if (!isValidSlug(localDirName))
                continue;
        } else {
            const QString metaSkill = meta.value("skill_name");
            localDirName = isValidSlug(metaSkill) ? metaSkill : packId;
        }

        const QString localDir = !cand.envLocalDir.isEmpty()
            ? absoluteNormalizedPath(cand.envLocalDir)
            : absoluteNormalizedPath(localBase + "/" + localDirName);
        const QString localDb = localDir + "/local.db";
        if (dbPathsAlias(canonUp, localDb, DbFamilyRole::Upstream, DbFamilyRole::Local)
            || dbPathsAlias(canonUp, m_registryPath, DbFamilyRole::Upstream, DbFamilyRole::Registry)
            || dbPathsAlias(localDb, m_registryPath, DbFamilyRole::Local, DbFamilyRole::Registry)) {
            continue;
        }

        QString packName = meta.value("pack_name").trimmed();
        if (packName.isEmpty())
            packName = packId;
        const QString packDesc = meta.value("pack_description").trimmed();
        const QString upstreamRepo = meta.value("upstream_repo").trimmed();
        const QString expectedRouters = parseExpectedRoutersMeta(meta);
        bool repoMfInvalid = false;
        bool repoGitTimedOut = false;
        bool repoDeclaredUnresolved = false;
        const QString repoDir = findPackRepoDir(skillDir, &repoMfInvalid, &repoGitTimedOut, &repoDeclaredUnresolved, packRoot);
        if (repoMfInvalid || repoGitTimedOut || repoDeclaredUnresolved)
            continue;

        if (addPackImpl(packId, packName, packDesc, canonUp, localDb, cliPath, repoDir, upstreamRepo, expectedRouters, packRoot, false)) {
            seenPaths.insert(canonUp);
            seenIds.insert(packId);
        }
    }
}

void Backend::loadPacksFromRegistry() {
    const QList<PackRecord> prevRecords = m_packRecords;
    auto invalidateChangedCaches = [&]() {
        QHash<QString, PackRecord> newById;
        for (const PackRecord &rec : m_packRecords)
            newById.insert(rec.id, rec);
        for (const PackRecord &prev : prevRecords) {
            if (!newById.contains(prev.id) || !packRegistrationsEqual(prev, newById.value(prev.id))) {
                m_cachedUpdateByPack.remove(prev.id);
                m_cachedUpstreamGenByPack.remove(prev.id);
                m_cachedUpdateRepoDirByPack.remove(prev.id);
            }
        }
    };
    m_packRecords.clear();
    m_packs.clear();
    if (m_regConnDevIno.second == 0 || !QSqlDatabase::contains(m_regConnName)) {
        invalidateChangedCaches();
        emit packsChanged();
        return;
    }
    QSqlDatabase db = QSqlDatabase::database(m_regConnName, false);
    if (!db.isOpen()) {
        invalidateChangedCaches();
        emit packsChanged();
        return;
    }

    // F3 + Core F24: collect ALL rows first, verify absolute paths, recover pack_root if safe, then validate aliases two-pass.
    QList<PackRecord> rawRecords;
    QSqlQuery q(db);
    if (q.exec("SELECT id, name, description, upstream_db, local_db, cli_path, pack_root, repo_dir, upstream_repo, expected_routers "
               "FROM packs ORDER BY name ASC, id ASC")) {
        while (q.next()) {
            const QString rawUp = q.value(3).toString().trimmed();
            const QString rawLoc = q.value(4).toString().trimmed();
            const QString rawCli = q.value(5).toString().trimmed();
            const QString rawPackRoot = q.value(6).toString().trimmed();
            const QString rawRepo = q.value(7).toString().trimmed();

            if (!QFileInfo(rawUp).isAbsolute() || !QFileInfo(rawLoc).isAbsolute()
                || (!rawCli.isEmpty() && !QFileInfo(rawCli).isAbsolute())
                || (!rawPackRoot.isEmpty() && !QFileInfo(rawPackRoot).isAbsolute())
                || (!rawRepo.isEmpty() && !QFileInfo(rawRepo).isAbsolute())) {
                setLastError(QStringLiteral("Refusing relative database or executable paths for %1; re-register with absolute paths").arg(q.value(0).toString()));
                continue;
            }

            PackRecord rec;
            rec.id = q.value(0).toString();
            rec.name = q.value(1).toString();
            rec.description = q.value(2).toString();
            rec.upstreamDb = absoluteNormalizedPath(rawUp);
            rec.localDb = absoluteNormalizedPath(rawLoc);
            rec.cliPath = rawCli.isEmpty() ? QString() : absoluteNormalizedPath(rawCli);
            rec.packRootExplicit = !rawPackRoot.isEmpty();
            rec.packRoot = rawPackRoot.isEmpty() ? QString() : absoluteNormalizedPath(rawPackRoot);
            rec.repoDir = rawRepo.isEmpty() ? QString() : absoluteNormalizedPath(rawRepo);
            rec.upstreamRepo = q.value(8).toString();
            rec.expectedRouters = q.value(9).toString();

            if (!isValidPackId(rec.id)) {
                setLastError(QStringLiteral("Refusing invalid pack ID in registry: %1").arg(rec.id));
                continue;
            }
            if (QFileInfo(rec.localDb).fileName() != QStringLiteral("local.db")) {
                setLastError(QStringLiteral("Refusing non-canonical local_db path for %1").arg(rec.id));
                continue;
            }
            if (rec.packRoot.isEmpty() && !rec.cliPath.isEmpty()) {
                QString recoveredRoot;
                QString ignoredErr;
                if (verifyRegisteredCliPath(rec.cliPath, {}, rec.upstreamDb, {}, {}, &recoveredRoot, &ignoredErr, nullptr, rec.id))
                    rec.packRoot = recoveredRoot;
            }
            if (rec.packRoot.isEmpty() && !rec.upstreamDb.isEmpty())
                rec.packRoot = findRenderedPackRootFromUpstream(rec.upstreamDb);
            rawRecords << rec;
        }
    }

    const QHash<QString, QString> renderedRoots = collectDiscoverableRenderedRoots();
    const QStringList discoveredUpstreams = collectDiscoverableUpstreamPaths();
    for (PackRecord rec : rawRecords) {
        if (rec.packRoot.isEmpty() && !rec.upstreamDb.isEmpty())
            rec.packRoot = recoverRenderedPackRoot(rec.upstreamDb, &renderedRoots);
        QString aliasErr;
        if (!checkPackPathAliases(rec.id, rec.upstreamDb, rec.localDb, rawRecords, discoveredUpstreams, m_registryPath, &aliasErr)) {
            setLastError(aliasErr);
            continue;
        }

        m_packRecords << rec;
        m_packs << QVariantMap{
            {"id", rec.id},
            {"name", rec.name},
            {"description", rec.description},
            {"upstreamDb", rec.upstreamDb},
            {"localDb", rec.localDb},
            {"cliPath", rec.cliPath},
            {"packRoot", rec.packRoot},
            {"repoDir", rec.repoDir},
            {"upstreamRepo", rec.upstreamRepo},
            {"upstreamExists", QFileInfo::exists(rec.upstreamDb)},
        };
    }
    invalidateChangedCaches();
    emit packsChanged();
}

bool Backend::addPack(const QString &id, const QString &name, const QString &description,
                      const QString &upstreamDb, const QString &localDb, const QString &cliPath,
                      const QString &repoDir, const QString &upstreamRepo,
                      const QString &expectedRouters, const QString &packRoot) {
    return addPackImpl(id, name, description, upstreamDb, localDb, cliPath,
                       repoDir, upstreamRepo, expectedRouters, packRoot, true);
}

bool Backend::addPackImpl(const QString &id, const QString &name, const QString &description,
                          const QString &upstreamDb, const QString &localDb, const QString &cliPath,
                          const QString &repoDir, const QString &upstreamRepo,
                          const QString &expectedRouters, const QString &packRoot,
                          bool activateAfterSave) {
    const QString explicitId = id.trimmed();
    const QString cleanName = name.trimmed();
    const QString cleanUp = upstreamDb.trimmed();
    const QString cleanLoc = localDb.trimmed();
    const QString cleanCli = cliPath.trimmed();
    const QString cleanPackRoot = packRoot.trimmed();
    const QString cleanRepo = repoDir.trimmed();
    if (cleanName.isEmpty() || cleanUp.isEmpty() || cleanLoc.isEmpty()) {
        const QString err = QStringLiteral("Invalid pack registration fields");
        setLastError(err);
        setNotice(err);
        return false;
    }
    if (!QFileInfo(cleanUp).isAbsolute() || !QFileInfo(cleanLoc).isAbsolute()
        || (!cleanCli.isEmpty() && !QFileInfo(cleanCli).isAbsolute())
        || (!cleanPackRoot.isEmpty() && !QFileInfo(cleanPackRoot).isAbsolute())
        || (!cleanRepo.isEmpty() && !QFileInfo(cleanRepo).isAbsolute())) {
        const QString err = QStringLiteral("Pack registration paths must be absolute");
        setLastError(err);
        setNotice(err);
        return false;
    }

    const QString absUpPre = absoluteNormalizedPath(cleanUp);
    const QString upMetaPathPre = QFileInfo::exists(absUpPre) ? absUpPre : canonicalPathForCompare(absUpPre);
    const QHash<QString, QString> preMeta = QFileInfo::exists(upMetaPathPre) ? readUpstreamMeta(upMetaPathPre) : QHash<QString, QString>{};
    const QString metaPackId = preMeta.value(QStringLiteral("pack_id"));
    if (!metaPackId.isEmpty() && !isValidPackId(metaPackId)) {
        const QString err = QStringLiteral("Invalid pack_id in upstream.db meta: %1").arg(metaPackId);
        setLastError(err);
        setNotice(err);
        return false;
    }

    QString cleanId;
    if (!explicitId.isEmpty()) {
        if (!isValidPackId(explicitId)) {
            const QString err = QStringLiteral("Invalid pack ID: %1").arg(explicitId);
            setLastError(err);
            setNotice(err);
            return false;
        }
        if (!metaPackId.isEmpty() && explicitId != metaPackId) {
            const QString err = QStringLiteral("Pack ID '%1' does not match upstream.db meta pack_id '%2'")
                                    .arg(explicitId, metaPackId);
            setLastError(err);
            setNotice(err);
            return false;
        }
        cleanId = explicitId;
    } else if (!metaPackId.isEmpty()) {
        cleanId = metaPackId;
    } else {
        cleanId = slugify(cleanName);
        if (cleanId.size() > 128) {
            cleanId = cleanId.left(128);
            while (cleanId.endsWith('-'))
                cleanId.chop(1);
        }
    }
    if (!isValidPackId(cleanId)) {
        const QString err = QStringLiteral("Invalid pack registration fields");
        setLastError(err);
        setNotice(err);
        return false;
    }

    if (QFileInfo(cleanLoc).fileName() != QStringLiteral("local.db")) {
        const QString err = QStringLiteral("local_db path must end in local.db: %1").arg(cleanLoc);
        setLastError(err);
        setNotice(err);
        return false;
    }

    QString pathErr;
    if (!verifySafeSqliteAndSidecars(cleanLoc, &pathErr)) {
        setLastError(pathErr);
        setNotice(pathErr);
        return false;
    }

    const QString absUp = absoluteNormalizedPath(cleanUp);
    const QString absLoc = absoluteNormalizedPath(cleanLoc);
    const QStringList discoveredUpstreams = collectDiscoverableUpstreamPaths();
    QString aliasErr;
    if (!checkPackPathAliases(cleanId, cleanUp, cleanLoc, m_packRecords, discoveredUpstreams, m_registryPath, &aliasErr)
        || !checkPackPathAliases(cleanId, absUp, absLoc, m_packRecords, discoveredUpstreams, m_registryPath, &aliasErr)) {
        setLastError(aliasErr);
        setNotice(aliasErr);
        return false;
    }

    if (m_regConnDevIno.second == 0 || !QSqlDatabase::contains(m_regConnName))
        return false;
    QSqlDatabase db = QSqlDatabase::database(m_regConnName, false);
    if (!db.isOpen())
        return false;

    QString lockErr;
    AdvisoryFileLock regLock;
    if (!regLock.lockForRegistry(m_registryPath, &lockErr)) {
        setLastError(lockErr);
        setNotice(lockErr);
        return false;
    }
    if (!revalidateRegistryConnLocked(&lockErr)) {
        setLastError(lockErr);
        setNotice(lockErr);
        return false;
    }
    const uint sidecarMask = snapshotSidecarMask(m_registryPath);

    // Core F32: Re-query live packs rows under the advisory lock before writing.
    QList<PackRecord> liveRecords;
    PackRecord existingLiveRow;
    bool hasExistingLiveRow = false;
    QSqlQuery liveQ(db);
    if (!liveQ.exec("SELECT id, upstream_db, local_db, cli_path, pack_root, repo_dir FROM packs")) {
        const QString err = QStringLiteral("Failed reading live registry packs under lock: %1").arg(liveQ.lastError().text());
        setLastError(err);
        setNotice(err);
        return false;
    }
    while (liveQ.next()) {
        PackRecord lr;
        lr.id = liveQ.value(0).toString();
        lr.upstreamDb = absoluteNormalizedPath(liveQ.value(1).toString());
        lr.localDb = absoluteNormalizedPath(liveQ.value(2).toString());
        const QString lrCli = liveQ.value(3).toString().trimmed();
        const QString lrRoot = liveQ.value(4).toString().trimmed();
        const QString lrRepo = liveQ.value(5).toString().trimmed();
        lr.cliPath = lrCli.isEmpty() ? QString() : absoluteNormalizedPath(lrCli);
        lr.packRoot = lrRoot.isEmpty() ? QString() : absoluteNormalizedPath(lrRoot);
        lr.repoDir = lrRepo.isEmpty() ? QString() : absoluteNormalizedPath(lrRepo);
        liveRecords << lr;
        if (lr.id == cleanId) {
            existingLiveRow = lr;
            hasExistingLiveRow = true;
        }
    }
    QString liveAliasErr;
    if (!checkPackPathAliases(cleanId, cleanUp, cleanLoc, liveRecords, discoveredUpstreams, m_registryPath, &liveAliasErr)
        || !checkPackPathAliases(cleanId, absUp, absLoc, liveRecords, discoveredUpstreams, m_registryPath, &liveAliasErr)) {
        setLastError(liveAliasErr);
        setNotice(liveAliasErr);
        return false;
    }

    const QString absCli = cleanCli.isEmpty() ? QString() : absoluteNormalizedPath(cleanCli);
    QString absPackRoot = cleanPackRoot.isEmpty() ? QString() : absoluteNormalizedPath(cleanPackRoot);
    if (!absCli.isEmpty()) {
        QString recoveredRoot;
        QString cliErr;
        if (!verifyRegisteredCliPath(absCli, absPackRoot, absUp, {}, {}, &recoveredRoot, &cliErr, nullptr, cleanId)) {
            const QString err = cliErr.isEmpty()
                ? QStringLiteral("Failed to save pack %1: CLI verification failed").arg(cleanId)
                : cliErr;
            setLastError(err);
            setNotice(err);
            return false;
        }
        if (absPackRoot.isEmpty())
            absPackRoot = recoveredRoot;
    } else if (!absPackRoot.isEmpty()) {
        const QString canonRoot = resolveCanonicalPackRoot(absPackRoot, {});
        const ManifestPackIdentity mf = readPackManifestIdentity(canonRoot);
        if (canonRoot.isEmpty() || !mf.loaded || mf.manifestInvalid) {
            const QString err = mf.error.isEmpty()
                ? QStringLiteral("Failed to save pack %1: pack manifest is unreadable or invalid").arg(cleanId)
                : mf.error;
            setLastError(err);
            setNotice(err);
            return false;
        }
    }
    if (absPackRoot.isEmpty() && !absUp.isEmpty())
        absPackRoot = findRenderedPackRootFromUpstream(absUp);

    QString absRepo = cleanRepo.isEmpty() ? QString() : absoluteNormalizedPath(cleanRepo);
    if (absRepo.isEmpty()) {
        QString existingEffectivePackRoot = existingLiveRow.packRoot;
        if (hasExistingLiveRow && existingEffectivePackRoot.isEmpty()) {
            if (!existingLiveRow.cliPath.isEmpty()) {
                QString recRoot;
                QString ignoredErr;
                if (verifyRegisteredCliPath(existingLiveRow.cliPath, {}, existingLiveRow.upstreamDb, {}, {},
                                            &recRoot, &ignoredErr, nullptr, cleanId)) {
                    existingEffectivePackRoot = recRoot;
                }
            }
            if (existingEffectivePackRoot.isEmpty() && !existingLiveRow.upstreamDb.isEmpty())
                existingEffectivePackRoot = findRenderedPackRootFromUpstream(existingLiveRow.upstreamDb);
        }
        const bool samePackPaths = hasExistingLiveRow
            && canonicalPathForCompare(absUp) == canonicalPathForCompare(existingLiveRow.upstreamDb)
            && canonicalPathForCompare(absCli) == canonicalPathForCompare(existingLiveRow.cliPath)
            && canonicalPathForCompare(absPackRoot) == canonicalPathForCompare(existingEffectivePackRoot);
        if (samePackPaths && !existingLiveRow.repoDir.isEmpty()) {
            absRepo = existingLiveRow.repoDir;
        } else {
            bool repoMfInvalid = false;
            bool repoGitTimedOut = false;
            bool repoDeclaredUnresolved = false;
            absRepo = detectSourceRepoDirForPack(absPackRoot, absCli, &repoMfInvalid, &repoGitTimedOut, &repoDeclaredUnresolved);
            if (repoMfInvalid) {
                const QString err = QStringLiteral("Failed to save pack %1: pack manifest is unreadable or invalid").arg(cleanId);
                setLastError(err);
                setNotice(err);
                return false;
            }
            if (repoGitTimedOut) {
                const QString err = QStringLiteral("Failed to save pack %1: git repository verification timed out").arg(cleanId);
                setLastError(err);
                setNotice(err);
                return false;
            }
            if (repoDeclaredUnresolved) {
                const QString canonRoot = resolveCanonicalPackRoot(absPackRoot, absCli);
                const ManifestPackIdentity mf = canonRoot.isEmpty() ? ManifestPackIdentity{} : readPackManifestIdentity(canonRoot);
                const QString effectiveSrc = !mf.packDir.isEmpty() ? mf.packDir : canonRoot;
                if (!effectiveSrc.isEmpty() && (!QFileInfo(effectiveSrc).isDir() || dirOrAncestorHasGitMarker(effectiveSrc))) {
                    const QString err = !mf.packDir.isEmpty()
                        ? QStringLiteral("Failed to save pack %1: declared build_config.pack_dir is a broken or missing git checkout").arg(cleanId)
                        : QStringLiteral("Failed to save pack %1: pack root has a broken git checkout").arg(cleanId);
                    setLastError(err);
                    setNotice(err);
                    return false;
                }
            }
        }
    }

    QString resolvedRouters;
    bool hasExplicitRouters = false;
    QString resolvedUpstreamRepo = upstreamRepo.trimmed();
    const QString upMetaPath = QFileInfo::exists(absUp) ? absUp : canonicalPathForCompare(absUp);
    const QHash<QString, QString> upMeta = QFileInfo::exists(upMetaPath) ? readUpstreamMeta(upMetaPath) : QHash<QString, QString>{};
    if (!expectedRouters.trimmed().isEmpty()) {
        hasExplicitRouters = true;
        QStringList validRouters;
        for (const QString &r : expectedRouters.split(',', Qt::SkipEmptyParts)) {
            const QString tr = r.trimmed();
            if (isValidSlug(tr) && !validRouters.contains(tr))
                validRouters << tr;
        }
        resolvedRouters = validRouters.join(',');
    } else if (!upMeta.isEmpty()) {
        if (upMeta.contains(QStringLiteral("expected_routers_json"))) {
            hasExplicitRouters = true;
            resolvedRouters = parseExpectedRoutersMeta(upMeta);
        }
    }
    if (resolvedUpstreamRepo.isEmpty() && !upMeta.isEmpty()) {
        const QString metaRepo = upMeta.value(QStringLiteral("upstream_repo")).trimmed();
        if (!metaRepo.isEmpty() && isValidRepoSlug(metaRepo))
            resolvedUpstreamRepo = metaRepo;
    }
    if (resolvedUpstreamRepo.isEmpty() && !absPackRoot.isEmpty()) {
        const QString canonRoot = canonicalPathForCompare(absPackRoot);
        const ManifestPackIdentity mf = readPackManifestIdentity(canonRoot);
        if (mf.loaded && !mf.manifestInvalid && !mf.upstreamRepo.isEmpty() && isValidRepoSlug(mf.upstreamRepo))
            resolvedUpstreamRepo = mf.upstreamRepo;
    }

    QSqlQuery q(db);
    q.prepare(
        "INSERT INTO packs(id, name, description, upstream_db, local_db, cli_path, pack_root, repo_dir, upstream_repo, expected_routers, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET "
        "  name = excluded.name, description = excluded.description, upstream_db = excluded.upstream_db, "
        "  local_db = excluded.local_db, cli_path = excluded.cli_path, pack_root = excluded.pack_root, "
        "  repo_dir = excluded.repo_dir, upstream_repo = excluded.upstream_repo, "
        "  expected_routers = CASE "
        "    WHEN ? = 1 OR excluded.upstream_db != packs.upstream_db THEN excluded.expected_routers "
        "    ELSE packs.expected_routers "
        "  END, "
        "  updated_at = excluded.updated_at");
    q.addBindValue(cleanId);
    q.addBindValue(cleanName);
    q.addBindValue(nonNull(description.trimmed()));
    q.addBindValue(absUp);
    q.addBindValue(absLoc);
    q.addBindValue(nonNull(absCli));
    q.addBindValue(nonNull(absPackRoot));
    q.addBindValue(nonNull(absRepo));
    q.addBindValue(nonNull(resolvedUpstreamRepo));
    q.addBindValue(nonNull(resolvedRouters));
    q.addBindValue(utcNow());
    q.addBindValue(hasExplicitRouters ? 1 : 0);
    if (!q.exec()) {
        const QString err = QStringLiteral("Failed to save pack %1: %2").arg(cleanId, q.lastError().text());
        setLastError(err);
        setNotice(err);
        return false;
    }

    QString permErr;
    if (!tightenNewSidecarPermissions(m_registryPath, sidecarMask, &permErr)) {
        regLock.unlock();
        m_cachedUpdateByPack.remove(cleanId);
        m_cachedUpstreamGenByPack.remove(cleanId);
        m_cachedUpdateRepoDirByPack.remove(cleanId);
        reconcileActivePackAfterRegistryReload();
        setLastError(permErr);
        setNotice(permErr);
        return false;
    }
    {
        const QString absReg = absoluteNormalizedPath(m_registryPath);
        SafeDirHandle regDir;
        QString scErr;
        if (!regDir.open(QFileInfo(absReg).path(), &scErr)
            || !recordOpenSidecarDevInos(regDir, QFileInfo(absReg).fileName(), &m_regSidecarDevInos, &scErr)) {
            regLock.unlock();
            const QString combined = QStringLiteral("Saved pack %1, but %2").arg(cleanName, scErr);
            m_cachedUpdateByPack.remove(cleanId);
            m_cachedUpstreamGenByPack.remove(cleanId);
            m_cachedUpdateRepoDirByPack.remove(cleanId);
            reconcileActivePackAfterRegistryReload();
            setLastError(combined);
            setNotice(combined);
            return false;
        }
    }
    regLock.unlock();
    m_cachedUpdateByPack.remove(cleanId);
    m_cachedUpstreamGenByPack.remove(cleanId);
    m_cachedUpdateRepoDirByPack.remove(cleanId);
    setLastError({});
    loadPacksFromRegistry();
    if (activateAfterSave) {
        selectPack(cleanId);
        setNotice(QStringLiteral("Saved pack %1").arg(cleanName));
    }
    return true;
}

void Backend::reconcileActivePackAfterRegistryReload(const QString &removedPackId) {
    loadPacksFromRegistry();
    PackRecord reloadedActive;
    for (const PackRecord &rec : m_packRecords) {
        if (rec.id == m_activePackId) {
            reloadedActive = rec;
            break;
        }
    }
    const bool activeRegMatches = !m_activePackId.isEmpty()
        && !reloadedActive.id.isEmpty()
        && packRegistrationsEqual(reloadedActive, m_activePack);
    if ((!removedPackId.isEmpty() && m_activePackId == removedPackId)
        || (!m_activePackId.isEmpty() && !activeRegMatches)) {
        if (m_activePackId != removedPackId && !reloadedActive.id.isEmpty()) {
            selectPack(m_activePackId);
        } else if (!m_packRecords.isEmpty()) {
            selectPack(m_packRecords.first().id);
        } else {
            clearActivePackState();
            m_activePackId.clear();
            m_activePackName.clear();
            m_activePack = PackRecord{};
            m_upstreamItems.clear();
            m_localItems.clear();
            m_selectedUpstream.clear();
            m_selectedLocal.clear();
            emit activePackChanged();
            emit upstreamListChanged();
            emit selectedUpstreamChanged();
            emit localListChanged();
            emit selectedLocalChanged();
            computeStatus();
        }
    }
}

QVariantMap Backend::packSnapshotForConfirm(const QString &packId) const {
    const QString cleanId = packId.trimmed();
    for (const PackRecord &rec : m_packRecords) {
        if (rec.id == cleanId) {
            return QVariantMap{
                {"id", rec.id},
                {"name", rec.name},
                {"description", rec.description},
                {"upstreamDb", rec.upstreamDb},
                {"localDb", rec.localDb},
                {"cliPath", rec.cliPath},
                {"packRoot", rec.packRoot},
                {"packRootExplicit", rec.packRootExplicit},
                {"repoDir", rec.repoDir},
                {"upstreamRepo", rec.upstreamRepo},
                {"expectedRouters", rec.expectedRouters},
            };
        }
    }
    return {};
}

bool Backend::removePack(const QString &packId, const QVariantMap &expectedRegistration) {
    if (m_regConnDevIno.second == 0 || !QSqlDatabase::contains(m_regConnName))
        return false;
    QSqlDatabase db = QSqlDatabase::database(m_regConnName, false);
    const QString cleanId = packId.trimmed();
    if (!db.isOpen() || cleanId.isEmpty())
        return false;

    PackRecord expectedRec;
    bool hasExpected = false;
    if (!expectedRegistration.isEmpty()) {
        expectedRec.id = expectedRegistration.value(QStringLiteral("id")).toString().trimmed();
        expectedRec.name = expectedRegistration.value(QStringLiteral("name")).toString();
        expectedRec.description = expectedRegistration.value(QStringLiteral("description")).toString();
        expectedRec.upstreamDb = expectedRegistration.value(QStringLiteral("upstreamDb")).toString();
        expectedRec.localDb = expectedRegistration.value(QStringLiteral("localDb")).toString();
        expectedRec.cliPath = expectedRegistration.value(QStringLiteral("cliPath")).toString();
        expectedRec.packRoot = expectedRegistration.value(QStringLiteral("packRoot")).toString();
        expectedRec.packRootExplicit = expectedRegistration.contains(QStringLiteral("packRootExplicit"))
            ? expectedRegistration.value(QStringLiteral("packRootExplicit")).toBool()
            : !expectedRec.packRoot.isEmpty();
        expectedRec.repoDir = expectedRegistration.value(QStringLiteral("repoDir")).toString();
        expectedRec.upstreamRepo = expectedRegistration.value(QStringLiteral("upstreamRepo")).toString();
        expectedRec.expectedRouters = expectedRegistration.value(QStringLiteral("expectedRouters")).toString();
        hasExpected = (expectedRec.id == cleanId);
    } else {
        for (const PackRecord &rec : m_packRecords) {
            if (rec.id == cleanId) {
                expectedRec = rec;
                hasExpected = true;
                break;
            }
        }
    }

    if (t_beforeRemovePackLockAcquireHook) {
        auto hook = std::move(t_beforeRemovePackLockAcquireHook);
        t_beforeRemovePackLockAcquireHook = nullptr;
        hook();
    }

    QString lockErr;
    AdvisoryFileLock regLock;
    if (!regLock.lockForRegistry(m_registryPath, &lockErr)) {
        setLastError(lockErr);
        setNotice(lockErr);
        return false;
    }
    if (!revalidateRegistryConnLocked(&lockErr)) {
        setLastError(lockErr);
        setNotice(lockErr);
        return false;
    }
    const uint sidecarMask = snapshotSidecarMask(m_registryPath);

    // F139: Verify the live registry row still matches the UI-confirmed registration before deleting.
    {
        QSqlQuery liveQ(db);
        liveQ.prepare(
            "SELECT id, name, description, upstream_db, local_db, cli_path, pack_root, repo_dir, upstream_repo, expected_routers "
            "FROM packs WHERE id = ?");
        liveQ.addBindValue(cleanId);
        if (!liveQ.exec()) {
            regLock.unlock();
            const QString errMsg = QStringLiteral("Failed verifying pack %1 before removal: %2").arg(cleanId, liveQ.lastError().text());
            reconcileActivePackAfterRegistryReload(QString());
            setLastError(errMsg);
            setNotice(errMsg);
            return false;
        }
        if (!liveQ.next()) {
            regLock.unlock();
            m_cachedUpdateByPack.remove(cleanId);
            m_cachedUpstreamGenByPack.remove(cleanId);
            m_cachedUpdateRepoDirByPack.remove(cleanId);
            reconcileActivePackAfterRegistryReload(QString());
            const QString errMsg = QStringLiteral("Pack %1 was not present in registry").arg(cleanId);
            setLastError(errMsg);
            setNotice(errMsg);
            return false;
        }
        const QString rawUp = liveQ.value(3).toString().trimmed();
        const QString rawLoc = liveQ.value(4).toString().trimmed();
        const QString rawCli = liveQ.value(5).toString().trimmed();
        const QString rawPackRoot = liveQ.value(6).toString().trimmed();
        const QString rawRepo = liveQ.value(7).toString().trimmed();
        PackRecord liveRec;
        liveRec.id = liveQ.value(0).toString();
        liveRec.name = liveQ.value(1).toString();
        liveRec.description = liveQ.value(2).toString();
        liveRec.upstreamDb = QFileInfo(rawUp).isAbsolute() ? absoluteNormalizedPath(rawUp) : rawUp;
        liveRec.localDb = QFileInfo(rawLoc).isAbsolute() ? absoluteNormalizedPath(rawLoc) : rawLoc;
        liveRec.cliPath = rawCli.isEmpty() ? QString() : (QFileInfo(rawCli).isAbsolute() ? absoluteNormalizedPath(rawCli) : rawCli);
        liveRec.packRootExplicit = !rawPackRoot.isEmpty();
        liveRec.packRoot = rawPackRoot.isEmpty() ? QString() : (QFileInfo(rawPackRoot).isAbsolute() ? absoluteNormalizedPath(rawPackRoot) : rawPackRoot);
        liveRec.repoDir = rawRepo.isEmpty() ? QString() : (QFileInfo(rawRepo).isAbsolute() ? absoluteNormalizedPath(rawRepo) : rawRepo);
        liveRec.upstreamRepo = liveQ.value(8).toString();
        liveRec.expectedRouters = liveQ.value(9).toString();
        if (liveRec.packRoot.isEmpty() && !liveRec.cliPath.isEmpty() && QFileInfo(liveRec.cliPath).isAbsolute() && QFileInfo(liveRec.upstreamDb).isAbsolute()) {
            QString recoveredRoot;
            QString ignoredErr;
            if (verifyRegisteredCliPath(liveRec.cliPath, {}, liveRec.upstreamDb, {}, {}, &recoveredRoot, &ignoredErr, nullptr, liveRec.id))
                liveRec.packRoot = recoveredRoot;
        }
        if (liveRec.packRoot.isEmpty() && !liveRec.upstreamDb.isEmpty() && QFileInfo(liveRec.upstreamDb).isAbsolute())
            liveRec.packRoot = findRenderedPackRootFromUpstream(liveRec.upstreamDb);
        if (liveRec.packRoot.isEmpty() && !liveRec.upstreamDb.isEmpty() && QFileInfo(liveRec.upstreamDb).isAbsolute()) {
            const QHash<QString, QString> renderedRoots = collectDiscoverableRenderedRoots();
            liveRec.packRoot = recoverRenderedPackRoot(liveRec.upstreamDb, &renderedRoots);
        }
        if (!hasExpected || !packRegistrationsEqual(liveRec, expectedRec)) {
            regLock.unlock();
            reconcileActivePackAfterRegistryReload(QString());
            const QString errMsg = QStringLiteral("Pack %1 registration changed externally; removal canceled").arg(cleanId);
            setLastError(errMsg);
            setNotice(errMsg);
            return false;
        }
    }

    QSqlQuery q(db);
    q.prepare("DELETE FROM packs WHERE id = ?");
    q.addBindValue(cleanId);
    const bool execOk = q.exec();
    if (!execOk || q.numRowsAffected() <= 0) {
        regLock.unlock();
        const QString errMsg = (!execOk && !q.lastError().text().isEmpty())
            ? QStringLiteral("Failed removing pack %1: %2").arg(cleanId, q.lastError().text())
            : QStringLiteral("Pack %1 was not present in registry").arg(cleanId);
        if (execOk) {
            m_cachedUpdateByPack.remove(cleanId);
            m_cachedUpstreamGenByPack.remove(cleanId);
            m_cachedUpdateRepoDirByPack.remove(cleanId);
        }
        reconcileActivePackAfterRegistryReload(QString());
        setLastError(errMsg);
        setNotice(errMsg);
        return false;
    }

    QString permErr;
    if (!tightenNewSidecarPermissions(m_registryPath, sidecarMask, &permErr)) {
        regLock.unlock();
        m_cachedUpdateByPack.remove(cleanId);
        m_cachedUpstreamGenByPack.remove(cleanId);
        m_cachedUpdateRepoDirByPack.remove(cleanId);
        reconcileActivePackAfterRegistryReload(cleanId);
        setLastError(permErr);
        setNotice(permErr);
        return false;
    }
    {
        const QString absReg = absoluteNormalizedPath(m_registryPath);
        SafeDirHandle regDir;
        QString scErr;
        if (!regDir.open(QFileInfo(absReg).path(), &scErr)
            || !recordOpenSidecarDevInos(regDir, QFileInfo(absReg).fileName(), &m_regSidecarDevInos, &scErr)) {
            regLock.unlock();
            const QString combined = QStringLiteral("Removed pack %1, but %2").arg(cleanId, scErr);
            m_cachedUpdateByPack.remove(cleanId);
            m_cachedUpstreamGenByPack.remove(cleanId);
            m_cachedUpdateRepoDirByPack.remove(cleanId);
            reconcileActivePackAfterRegistryReload(cleanId);
            setLastError(combined);
            setNotice(combined);
            return false;
        }
    }
    regLock.unlock();
    m_cachedUpdateByPack.remove(cleanId);
    m_cachedUpstreamGenByPack.remove(cleanId);
    m_cachedUpdateRepoDirByPack.remove(cleanId);
    reconcileActivePackAfterRegistryReload(cleanId);
    return true;
}

bool Backend::selectPack(const QString &packId) {
    for (const PackRecord &rec : m_packRecords) {
        if (rec.id == packId) {
            m_activePack = rec;
            m_activePackId = rec.id;
            m_activePackName = rec.name;
            m_upstreamCategory.clear();
            m_upstreamStatusFilter.clear();
            m_upstreamSkillSource.clear();
            m_upstreamSkillTier.clear();
            m_upstreamSkillDocFilter.clear();
            m_upstreamSearch.clear();
            m_localSearch.clear();
            m_selectedUpstreamId.clear();
            m_selectedLocalId.clear();

            openActivePackDatabases();
            m_upstreamSection = preferredUpstreamSection();

            loadUpstreamCategories();
            loadUpstreamSkillSources();
            loadUpstreamSkillTiers();
            emit activePackChanged();
            emit upstreamFilterChanged();
            emit localFilterChanged();
            reloadUpstreamList();
            reloadLocalList();
            computeStatus(m_cachedUpdateByPack.value(m_activePackId));
            return true;
        }
    }
    setLastError(QStringLiteral("Pack '%1' is not registered").arg(packId));
    return false;
}

QString Backend::activeLocalDbIdentity() const {
    if (!m_localOpen || m_localConnDevIno.second == 0)
        return {};
    return QStringLiteral("%1:%2").arg(m_localConnDevIno.first).arg(m_localConnDevIno.second);
}

QString Backend::captureLocalDbIdentityForDraft() const {
    if (m_localOpen && m_localConnDevIno.second != 0)
        return activeLocalDbIdentity();
    if (m_activePack.localDb.isEmpty())
        return QStringLiteral("__UNVERIFIED__");
    struct stat st {};
    const QByteArray encodedLoc = QFile::encodeName(m_activePack.localDb);
    if (::lstat(encodedLoc.constData(), &st) != 0 && errno == ENOENT)
        return QStringLiteral("__ABSENT__");
    return QStringLiteral("__UNVERIFIED__");
}

bool Backend::verifyExpectedLocalDbIdentityBeforeOpen(const QString &expectedDbIdentity, const QString &actionLabel,
                                                     QString *errOut) const {
    if (expectedDbIdentity == QLatin1String("__UNVERIFIED__")) {
        if (errOut) {
            *errOut = QStringLiteral("Local database could not be verified when draft opened; reload before %1")
                          .arg(actionLabel);
        }
        return false;
    }
    const QByteArray encodedLoc = QFile::encodeName(m_activePack.localDb);
    if (expectedDbIdentity == QLatin1String("__ABSENT__")) {
        struct stat st {};
        if (m_localOpen || ::lstat(encodedLoc.constData(), &st) == 0 || errno != ENOENT) {
            if (errOut)
                *errOut = QStringLiteral("Local database appeared after draft opened; reload before %1").arg(actionLabel);
            return false;
        }
        return true;
    }
    if (expectedDbIdentity.isEmpty())
        return true;
    if (m_localOpen && activeLocalDbIdentity() != expectedDbIdentity) {
        if (errOut)
            *errOut = QStringLiteral("Local database identity changed; reload before %1").arg(actionLabel);
        return false;
    }
    struct stat st {};
    if (::lstat(encodedLoc.constData(), &st) != 0 || !S_ISREG(st.st_mode)) {
        if (errOut)
            *errOut = QStringLiteral("Local database was replaced or removed; reload before %1").arg(actionLabel);
        return false;
    }
    const QString diskIdent = QStringLiteral("%1:%2")
        .arg(static_cast<quint64>(st.st_dev))
        .arg(static_cast<quint64>(st.st_ino));
    if (diskIdent != expectedDbIdentity) {
        if (errOut)
            *errOut = QStringLiteral("Local database was replaced on disk; reload before %1").arg(actionLabel);
        return false;
    }
    return true;
}

QString Backend::activeUpstreamGeneration() const {
    if (!m_upstreamOpen || m_upConnDevIno.second == 0)
        return {};
    return QStringLiteral("%1:%2:%3:%4:%5")
        .arg(m_upConnDevIno.first)
        .arg(m_upConnDevIno.second)
        .arg(m_upConnSize)
        .arg(m_upConnMtime.first)
        .arg(m_upConnMtime.second);
}

void Backend::clearActivePackState() {
    closeActivePackDatabases();
    m_activePackId.clear();
    m_activePackName.clear();
    m_activePack = PackRecord{};
    m_hasProblems = false;
    m_hasSkills = false;
    m_hasAssets = false;
    m_upstreamCategories.clear();
    m_upstreamSkillSources.clear();
    m_upstreamSkillTiers.clear();
    m_upstreamSkillTierBySlug.clear();
    m_upstreamSkillTier.clear();
    m_upstreamItems.clear();
    m_upstreamTotalCount = 0;
    m_selectedUpstreamId.clear();
    m_selectedUpstream.clear();
    m_localItems.clear();
    m_selectedLocalId.clear();
    m_selectedLocal.clear();
    emit activePackChanged();
    emit upstreamFilterChanged();
    emit upstreamListChanged();
    emit selectedUpstreamChanged();
    emit localFilterChanged();
    emit localListChanged();
    emit selectedLocalChanged();
}

void Backend::closeActivePackDatabases() {
    m_upstreamOpen = false;
    m_upstreamHealthy = false;
    m_localOpen = false;
    m_lastSavedLocalRevision.clear();
    m_upConnDevIno = qMakePair<quint64, quint64>(0, 0);
    m_upConnSize = -1;
    m_upConnMtime = qMakePair<qint64, qint64>(0, 0);
    const bool hadId = (m_localConnDevIno.second != 0);
    m_localConnDevIno = qMakePair<quint64, quint64>(0, 0);
    if (hadId)
        emit localDbIdentityChanged();
    if (QSqlDatabase::contains(m_upConnName)) {
        {
            QSqlDatabase db = QSqlDatabase::database(m_upConnName);
            db.close();
        }
        QSqlDatabase::removeDatabase(m_upConnName);
    }
    if (QSqlDatabase::contains(m_locConnName)) {
        {
            QSqlDatabase db = QSqlDatabase::database(m_locConnName);
            db.close();
        }
        QSqlDatabase::removeDatabase(m_locConnName);
    }
}

bool Backend::verifyActiveUpstreamReady(QHash<QString, QString> *metaOut, QString *errOut,
                                        const QString &requiredSourceSlug, bool *sourceMissingOnlyOut,
                                        const QString &requiredSourceType) const {
    if (metaOut)
        metaOut->clear();
    if (sourceMissingOnlyOut)
        *sourceMissingOnlyOut = false;
    if (m_activePack.id.isEmpty() || m_activePack.upstreamDb.isEmpty()) {
        if (errOut)
            *errOut = QStringLiteral("Active pack upstream database is not configured");
        return false;
    }
    const QFileInfo upFi(m_activePack.upstreamDb);
    if (!upFi.exists() || !upFi.isFile()) {
        if (errOut)
            *errOut = QStringLiteral("upstream.db missing or not a regular file");
        return false;
    }
    if (!quickCheckDb(m_activePack.upstreamDb)) {
        if (errOut)
            *errOut = QStringLiteral("upstream.db failed quick_check");
        return false;
    }
    const QString tmpName = QStringLiteral("opinionated_up_verify_%1").arg(g_connSeq.fetch_add(1));
    QHash<QString, QString> meta;
    bool validSchema = false;
    bool sourceFound = true;
    bool sourceAmbiguous = false;
    const QString reqSlug = requiredSourceSlug.trimmed();
    const QString reqType = requiredSourceType.trimmed().toLower();
    {
        QSqlDatabase up = QSqlDatabase::addDatabase("QSQLITE", tmpName);
        up.setDatabaseName(m_activePack.upstreamDb);
        up.setConnectOptions("QSQLITE_OPEN_READONLY");
        if (!up.open()) {
            if (errOut)
                *errOut = QStringLiteral("Failed opening upstream.db: %1").arg(up.lastError().text());
        } else {
            const bool requireFull = !m_activePack.packRoot.trimmed().isEmpty() || !m_activePack.cliPath.trimmed().isEmpty();
            validSchema = validateUpstreamSchemaAndContent(up, &meta, errOut, requireFull);
            if (validSchema && !reqSlug.isEmpty()) {
                QSet<QString> tables;
                QSqlQuery tq(up);
                if (tq.exec("SELECT name FROM sqlite_master WHERE type='table'")) {
                    while (tq.next())
                        tables.insert(tq.value(0).toString());
                }
                auto hasRow = [&up](const QString &sql, const QVariantList &binds) -> bool {
                    QSqlQuery q(up);
                    q.prepare(sql);
                    for (const QVariant &b : binds)
                        q.addBindValue(b);
                    return q.exec() && q.next();
                };
                if (reqType == QLatin1String("problem")) {
                    // UI F80: Typed problem drafts store the literal database slug (do NOT strip 'corpus:').
                    sourceFound = tables.contains(QStringLiteral("problems"))
                        && hasRow(QStringLiteral("SELECT 1 FROM problems WHERE slug = ? LIMIT 1"), {reqSlug});
                } else if (reqType == QLatin1String("skill")) {
                    if (reqSlug.startsWith(QStringLiteral("skill:"))) {
                        const QString rest = reqSlug.mid(6);
                        const int slash = rest.indexOf('/');
                        if (slash >= 0 && tables.contains(QStringLiteral("skill_docs"))) {
                            sourceFound = hasRow(QStringLiteral("SELECT 1 FROM skill_docs WHERE skill_name = ? AND filename = ? LIMIT 1"),
                                                 {rest.left(slash), rest.mid(slash + 1)});
                        } else if (tables.contains(QStringLiteral("skills"))) {
                            sourceFound = hasRow(QStringLiteral("SELECT 1 FROM skills WHERE name = ? LIMIT 1"), {rest});
                        } else {
                            sourceFound = false;
                        }
                    } else {
                        sourceFound = tables.contains(QStringLiteral("skills"))
                            && hasRow(QStringLiteral("SELECT 1 FROM skills WHERE name = ? LIMIT 1"), {reqSlug});
                    }
                } else if (reqType == QLatin1String("section")) {
                    sourceFound = tables.contains(QStringLiteral("skill_sections"))
                        && hasRow(QStringLiteral("SELECT 1 FROM skill_sections WHERE section_id = ? LIMIT 1"), {reqSlug});
                } else if (reqType == QLatin1String("asset")) {
                    const QString bare = reqSlug.startsWith(QStringLiteral("asset:")) ? reqSlug.mid(6) : reqSlug;
                    sourceFound = tables.contains(QStringLiteral("assets"))
                        && hasRow(QStringLiteral("SELECT 1 FROM assets WHERE name = ? LIMIT 1"), {bare});
                } else if (reqSlug.startsWith(QStringLiteral("skill:"))) {
                    // F101: Builder-generated section IDs start with 'skill:' (e.g. skill:omarchy#overview); check skill_sections first.
                    if (tables.contains(QStringLiteral("skill_sections"))
                        && hasRow(QStringLiteral("SELECT 1 FROM skill_sections WHERE section_id = ? LIMIT 1"), {reqSlug})) {
                        sourceFound = true;
                    } else {
                        const QString rest = reqSlug.mid(6);
                        const int slash = rest.indexOf('/');
                        if (slash >= 0 && tables.contains(QStringLiteral("skill_docs"))) {
                            sourceFound = hasRow(QStringLiteral("SELECT 1 FROM skill_docs WHERE skill_name = ? AND filename = ? LIMIT 1"),
                                                 {rest.left(slash), rest.mid(slash + 1)});
                        } else if (tables.contains(QStringLiteral("skills"))) {
                            sourceFound = hasRow(QStringLiteral("SELECT 1 FROM skills WHERE name = ? LIMIT 1"), {rest});
                        } else {
                            sourceFound = false;
                        }
                    }
                } else if (reqSlug.startsWith(QStringLiteral("asset:"))) {
                    sourceFound = tables.contains(QStringLiteral("assets"))
                        && hasRow(QStringLiteral("SELECT 1 FROM assets WHERE name = ? LIMIT 1"), {reqSlug.mid(6)});
                } else {
                    // UI F79: Untagged relinked manual slugs require an unambiguous single-table match.
                    int matchCount = 0;
                    if (tables.contains(QStringLiteral("problems"))) {
                        const bool exactProb = hasRow(QStringLiteral("SELECT 1 FROM problems WHERE slug = ? LIMIT 1"), {reqSlug});
                        const bool strippedProb = !exactProb && reqSlug.startsWith(QStringLiteral("corpus:"))
                            && hasRow(QStringLiteral("SELECT 1 FROM problems WHERE slug = ? LIMIT 1"), {reqSlug.mid(7)});
                        if (exactProb || strippedProb)
                            ++matchCount;
                    }
                    if (tables.contains(QStringLiteral("skills"))
                        && hasRow(QStringLiteral("SELECT 1 FROM skills WHERE name = ? LIMIT 1"), {reqSlug})) {
                        ++matchCount;
                    }
                    if (tables.contains(QStringLiteral("skill_sections"))
                        && hasRow(QStringLiteral("SELECT 1 FROM skill_sections WHERE section_id = ? LIMIT 1"), {reqSlug})) {
                        ++matchCount;
                    }
                    if (tables.contains(QStringLiteral("assets"))
                        && hasRow(QStringLiteral("SELECT 1 FROM assets WHERE name = ? LIMIT 1"), {reqSlug})) {
                        ++matchCount;
                    }
                    if (matchCount > 1)
                        sourceAmbiguous = true;
                    sourceFound = (matchCount == 1);
                }
            }
            up.close();
        }
    }
    QSqlDatabase::removeDatabase(tmpName);
    if (!validSchema)
        return false;
    if (metaOut)
        *metaOut = meta;

    const QString metaPackId = meta.value(QStringLiteral("pack_id"));
    const QString metaSkill = meta.value(QStringLiteral("skill_name"));
    const QString metaCli = meta.value(QStringLiteral("cli_name"));
    if (!metaPackId.isEmpty() && metaPackId != m_activePack.id) {
        if (errOut)
            *errOut = QStringLiteral("upstream.db pack_id '%1' does not match active pack '%2'")
                          .arg(metaPackId, m_activePack.id);
        return false;
    }

    QString effectivePackRoot = m_activePack.packRoot;
    if (effectivePackRoot.isEmpty() && !m_activePack.upstreamDb.isEmpty())
        effectivePackRoot = recoverRenderedPackRoot(m_activePack.upstreamDb);

    if (!effectivePackRoot.isEmpty()) {
        if (!isRenderedPackRootDir(effectivePackRoot)) {
            if (errOut)
                *errOut = QStringLiteral("Active pack packRoot is invalid: %1").arg(effectivePackRoot);
            return false;
        }
        const QString canonRoot = QFileInfo(effectivePackRoot).canonicalFilePath();
        const ManifestPackIdentity mf = readPackManifestIdentity(canonRoot);
        if (!mf.loaded || mf.manifestInvalid) {
            if (errOut)
                *errOut = mf.error.isEmpty() ? QStringLiteral("Active pack manifest unreadable or invalid") : mf.error;
            return false;
        }
        // UI F82: Any pack with .skillpack-manifest.json is rendered and requires valid non-empty meta identity.
        if (metaPackId.isEmpty() || !isValidPackId(metaPackId) || metaPackId != m_activePack.id) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db pack_id '%1' missing, invalid, or mismatched with '%2'")
                              .arg(metaPackId, m_activePack.id);
            return false;
        }
        const QFileInfo skillDirFi(canonRoot + "/" + metaSkill);
        if (metaSkill.isEmpty() || !isValidSlug(metaSkill) || !skillDirFi.exists() || !skillDirFi.isDir() || skillDirFi.isSymLink()) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db skill_name '%1' missing or invalid directory under packRoot").arg(metaSkill);
            return false;
        }
        const QString canonUp = QFileInfo(m_activePack.upstreamDb).canonicalFilePath();
        if (!canonUp.isEmpty() && canonUp.startsWith(canonRoot + "/")
            && canonUp != (canonRoot + "/" + metaSkill + "/data/upstream.db")) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db path under packRoot does not match upstream.db skill_name '%1'").arg(metaSkill);
            return false;
        }
        if (metaCli.isEmpty() || !isValidSlug(metaCli)) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db cli_name '%1' missing or invalid").arg(metaCli);
            return false;
        }
        if (mf.packId.isEmpty() || !isValidPackId(mf.packId)) {
            if (errOut)
                *errOut = QStringLiteral("Active pack manifest missing or invalid pack_id");
            return false;
        }
        if (metaPackId != mf.packId) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db pack_id '%1' does not match manifest pack_id '%2'")
                              .arg(metaPackId, mf.packId);
            return false;
        }
        if (!mf.skillName.isEmpty() && metaSkill != mf.skillName) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db skill_name '%1' does not match manifest skill_name '%2'")
                              .arg(metaSkill, mf.skillName);
            return false;
        }
        if (!mf.cliName.isEmpty() && metaCli != mf.cliName) {
            if (errOut)
                *errOut = QStringLiteral("upstream.db cli_name '%1' does not match manifest cli_name '%2'")
                              .arg(metaCli, mf.cliName);
            return false;
        }
    }
    if (!m_activePack.cliPath.isEmpty()) {
        if (!verifyRegisteredCliPath(m_activePack.cliPath, m_activePack.packRoot, m_activePack.upstreamDb,
                                     metaSkill, metaCli, nullptr, errOut, &meta, m_activePack.id)) {
            return false;
        }
    }
    if (!reqSlug.isEmpty() && !sourceFound) {
        if (sourceMissingOnlyOut)
            *sourceMissingOnlyOut = true;
        if (errOut) {
            *errOut = sourceAmbiguous
                ? QStringLiteral("Upstream source slug '%1' is ambiguous across multiple upstream tables").arg(reqSlug)
                : QStringLiteral("Upstream source record '%1' no longer exists in upstream.db").arg(reqSlug);
        }
        return false;
    }
    return true;
}

bool Backend::reopenUpstreamIfChanged() {
    const auto closeUpConn = [&]() {
        m_upstreamOpen = false;
        m_upstreamHealthy = false;
        m_hasProblems = false;
        m_hasSkills = false;
        m_hasAssets = false;
        m_upConnDevIno = qMakePair<quint64, quint64>(0, 0);
        m_upConnSize = -1;
        m_upConnMtime = qMakePair<qint64, qint64>(0, 0);
        if (QSqlDatabase::contains(m_upConnName)) {
            {
                QSqlDatabase db = QSqlDatabase::database(m_upConnName);
                db.close();
            }
            QSqlDatabase::removeDatabase(m_upConnName);
        }
    };

    if (m_activePack.upstreamDb.isEmpty()) {
        const bool hadState = m_upstreamOpen || QSqlDatabase::contains(m_upConnName) || m_upConnDevIno.second != 0;
        closeUpConn();
        return hadState;
    }

    const QByteArray encodedUp = QFile::encodeName(m_activePack.upstreamDb);
    struct stat st {};
    if (::stat(encodedUp.constData(), &st) != 0 || !S_ISREG(st.st_mode)) {
        const bool hadState = m_upstreamOpen || QSqlDatabase::contains(m_upConnName) || m_upConnDevIno.second != 0;
        closeUpConn();
        return hadState;
    }

    const QPair<quint64, quint64> curDevIno(static_cast<quint64>(st.st_dev), static_cast<quint64>(st.st_ino));
    const qint64 curSize = static_cast<qint64>(st.st_size);
    const QPair<qint64, qint64> curMtime(static_cast<qint64>(st.st_mtim.tv_sec), static_cast<qint64>(st.st_mtim.tv_nsec));
    if (m_upstreamOpen && QSqlDatabase::contains(m_upConnName)
        && m_upConnDevIno == curDevIno && m_upConnSize == curSize && m_upConnMtime == curMtime) {
        return false;
    }

    for (int attempt = 0; attempt < 3; ++attempt) {
        closeUpConn();
        struct stat preSt {};
        if (::stat(encodedUp.constData(), &preSt) != 0 || !S_ISREG(preSt.st_mode))
            return true;

        QSqlDatabase up = QSqlDatabase::addDatabase("QSQLITE", m_upConnName);
        up.setDatabaseName(m_activePack.upstreamDb);
        up.setConnectOptions("QSQLITE_OPEN_READONLY");
        if (up.open()) {
            m_upstreamOpen = true;
            m_upConnDevIno = qMakePair(static_cast<quint64>(preSt.st_dev), static_cast<quint64>(preSt.st_ino));
            m_upConnSize = static_cast<qint64>(preSt.st_size);
            m_upConnMtime = qMakePair(static_cast<qint64>(preSt.st_mtim.tv_sec), static_cast<qint64>(preSt.st_mtim.tv_nsec));

            QHash<QString, QString> upMeta;
            QString upErr;
            if (verifyActiveUpstreamReady(&upMeta, &upErr)) {
                m_upstreamHealthy = true;
                populateUpstreamSections();
            }
            struct stat postSt {};
            if (::stat(encodedUp.constData(), &postSt) == 0 && S_ISREG(postSt.st_mode)
                && static_cast<quint64>(postSt.st_dev) == m_upConnDevIno.first
                && static_cast<quint64>(postSt.st_ino) == m_upConnDevIno.second
                && static_cast<qint64>(postSt.st_size) == m_upConnSize
                && static_cast<qint64>(postSt.st_mtim.tv_sec) == m_upConnMtime.first
                && static_cast<qint64>(postSt.st_mtim.tv_nsec) == m_upConnMtime.second) {
                return true;
            }
            continue;
        }
        closeUpConn();
        return true;
    }
    closeUpConn();
    return true;
}

void Backend::populateUpstreamSections() {
    if (!m_upstreamOpen) {
        m_hasProblems = false;
        m_hasSkills = false;
        m_hasAssets = false;
        m_hasNonEmptyAssets = false;
        return;
    }
    QSqlDatabase up = QSqlDatabase::database(m_upConnName);
    QSqlQuery q(up);
    QSet<QString> tables;
    if (q.exec("SELECT name FROM sqlite_master WHERE type='table'")) {
        while (q.next())
            tables.insert(q.value(0).toString());
    }
    m_hasProblems = tables.contains("problems");
    m_hasSkills = tables.contains("skills") && tables.contains("skill_docs");
    m_hasAssets = tables.contains("assets");
    m_hasNonEmptyAssets = m_hasAssets && q.exec("SELECT 1 FROM assets LIMIT 1") && q.next();
}

QString Backend::preferredUpstreamSection() const {
    if (m_hasSkills)
        return QStringLiteral("skills");
    if (m_hasAssets && m_hasNonEmptyAssets)
        return QStringLiteral("assets");
    if (m_hasProblems)
        return QStringLiteral("corpus");
    if (m_hasAssets)
        return QStringLiteral("assets");
    return QStringLiteral("skills");
}

void Backend::openActivePackDatabases() {
    closeActivePackDatabases();
    m_hasProblems = false;
    m_hasSkills = false;
    m_hasAssets = false;
    m_hasNonEmptyAssets = false;

    QString aliasErr;
    const QStringList discoveredUpstreams = collectDiscoverableUpstreamPaths();
    if (!checkPackPathAliases(m_activePack.id, m_activePack.upstreamDb, m_activePack.localDb,
                              m_packRecords, discoveredUpstreams, m_registryPath, &aliasErr)) {
        setLastError(aliasErr);
        setNotice(aliasErr);
        return;
    }

    reopenUpstreamIfChanged();

    if (!m_activePack.localDb.isEmpty()) {
        if (QFileInfo(m_activePack.localDb).fileName() != QStringLiteral("local.db")) {
            const QString err = QStringLiteral("Refusing non-canonical local DB path: %1").arg(m_activePack.localDb);
            setLastError(err);
            setNotice(err);
            return;
        }
        QString err;
        if (!verifySafeSqliteAndSidecars(m_activePack.localDb, &err)) {
            setLastError(err);
            setNotice(err);
            return;
        }
        const QFileInfo fi(m_activePack.localDb);
        if (fi.exists()) {
            if (!ensureLocalSchema()) {
                if (QSqlDatabase::contains(m_locConnName)) {
                    {
                        QSqlDatabase loc = QSqlDatabase::database(m_locConnName);
                        loc.close();
                    }
                    QSqlDatabase::removeDatabase(m_locConnName);
                }
                m_localOpen = false;
            }
        }
    }
}

namespace {

bool validateLocalMetaDdl(const QString &metaSql, const QSet<QString> &cols, const QStringList &pkCols) {
    if (cols != QSet<QString>{QStringLiteral("key"), QStringLiteral("value")}
        || pkCols != QStringList{QStringLiteral("key")}) {
        return false;
    }
    const QString norm = normalizeSql(metaSql);
    int prefixLen = -1;
    for (const QString &pfx : {QStringLiteral("create table \"local_meta\"("), QStringLiteral("create table local_meta(")}) {
        if (norm.startsWith(pfx)) {
            prefixLen = pfx.size();
            break;
        }
    }
    if (prefixLen < 0 || !norm.endsWith(')'))
        return false;
    QStringList clauses;
    if (!splitSqlClauses(norm.mid(prefixLen, norm.size() - prefixLen - 1), &clauses))
        return false;
    static const QSet<QString> allowed = {
        QStringLiteral("key text primary key"),
        QStringLiteral("key text not null primary key"),
        QStringLiteral("key text"),
        QStringLiteral("value text not null"),
        QStringLiteral("primary key(key)"),
    };
    QSet<QString> seen;
    for (const QString &c : clauses) {
        if (!allowed.contains(c) || seen.contains(c))
            return false;
        seen.insert(c);
    }
    return seen.contains(QStringLiteral("value text not null"));
}

bool inspectLocalDbConn(QSqlDatabase &db, bool jsonlExists, QString *statusOut, QString *errOut,
                        bool *ftsDesyncedOut = nullptr) {
    if (ftsDesyncedOut)
        *ftsDesyncedOut = false;
    static const QSet<QString> allowedTables = {
        QStringLiteral("local_meta"),
        QStringLiteral("local_entries"),
        QStringLiteral("local_fts"),
        QStringLiteral("local_fts_data"),
        QStringLiteral("local_fts_idx"),
        QStringLiteral("local_fts_docsize"),
        QStringLiteral("local_fts_config"),
        QStringLiteral("local_fts_content"),
        QStringLiteral("sqlite_sequence"),
        QStringLiteral("sqlite_stat1"),
        QStringLiteral("sqlite_stat2"),
        QStringLiteral("sqlite_stat3"),
        QStringLiteral("sqlite_stat4"),
    };
    static const QSet<QString> allowedIndexes = {
        QStringLiteral("idx_local_kind_active"),
        QStringLiteral("idx_local_source_slug"),
    };

    QSqlQuery q(db);
    if (!q.exec("SELECT name, type, sql FROM sqlite_master WHERE type IN ('table', 'view', 'index', 'trigger')")) {
        if (errOut)
            *errOut = QStringLiteral("Failed reading local.db sqlite_master: %1").arg(q.lastError().text());
        return false;
    }

    struct MasterObj {
        QString type;
        QString sql;
    };
    QHash<QString, MasterObj> master;
    while (q.next()) {
        const QString name = q.value(0).toString();
        const QString typ = q.value(1).toString();
        const QString sql = q.value(2).toString();
        if (typ == QStringLiteral("view") || typ == QStringLiteral("trigger")) {
            if (errOut)
                *errOut = QStringLiteral("Refusing local.db with unexpected %1 '%2'").arg(typ, name);
            return false;
        }
        if (typ == QStringLiteral("table") && !allowedTables.contains(name)) {
            if (errOut)
                *errOut = QStringLiteral("Refusing unrecognized table '%1' in local.db").arg(name);
            return false;
        }
        if (typ == QStringLiteral("index") && !name.startsWith(QStringLiteral("sqlite_autoindex_"))) {
            if (!allowedIndexes.contains(name)) {
                if (errOut)
                    *errOut = QStringLiteral("Refusing unrecognized index '%1' in local.db").arg(name);
                return false;
            }
            const QString normIdx = normalizeIndexSql(sql);
            const bool idxOk = (name == QStringLiteral("idx_local_kind_active"))
                ? (normIdx == normalizeIndexSql(QStringLiteral("CREATE INDEX idx_local_kind_active ON local_entries(kind, active)")))
                : (normIdx == normalizeIndexSql(QStringLiteral("CREATE INDEX idx_local_source_slug ON local_entries(source_slug)")));
            if (!idxOk) {
                if (errOut)
                    *errOut = QStringLiteral("Refusing unrecognized definition for index '%1' in local.db").arg(name);
                return false;
            }
        }
        master.insert(name, MasterObj{typ, sql});
    }

    if (master.isEmpty()) {
        if (jsonlExists) {
            if (errOut)
                *errOut = QStringLiteral("Legacy local.jsonl exists; run the pack CLI once to import before editing in the app.");
            return false;
        }
        if (statusOut)
            *statusOut = QStringLiteral("initializing");
        return true;
    }

    QHash<QString, QString> metaRows;
    const bool hasMeta = master.contains(QStringLiteral("local_meta"));
    if (hasMeta) {
        if (master.value(QStringLiteral("local_meta")).type != QStringLiteral("table")) {
            if (errOut)
                *errOut = QStringLiteral("local_meta is not a table");
            return false;
        }
        QSet<QString> metaCols;
        QStringList metaPks;
        if (!q.exec("PRAGMA table_info(local_meta)")) {
            if (errOut)
                *errOut = QStringLiteral("Failed inspecting local_meta: %1").arg(q.lastError().text());
            return false;
        }
        while (q.next()) {
            const QString col = q.value(1).toString();
            metaCols.insert(col);
            if (q.value(5).toInt() > 0)
                metaPks << col;
        }
        if (!validateLocalMetaDdl(master.value(QStringLiteral("local_meta")).sql, metaCols, metaPks)) {
            if (errOut)
                *errOut = QStringLiteral("Refusing local_meta with invalid schema or constraints");
            return false;
        }
        if (!q.exec("SELECT key, value FROM local_meta")) {
            if (errOut)
                *errOut = QStringLiteral("Failed reading local_meta: %1").arg(q.lastError().text());
            return false;
        }
        while (q.next())
            metaRows.insert(q.value(0).toString(), q.value(1).toString());
        if (metaRows.contains(QStringLiteral("schema_version"))) {
            const QString sv = metaRows.value(QStringLiteral("schema_version"));
            if (sv != QStringLiteral("1") && sv != QStringLiteral("2")) {
                if (errOut)
                    *errOut = QStringLiteral("Unsupported local.db schema_version: %1").arg(sv);
                return false;
            }
        }
        if (metaRows.contains(QStringLiteral("storage_mode"))) {
            const QString sm = metaRows.value(QStringLiteral("storage_mode"));
            if (sm != QStringLiteral("sqlite") && sm != QStringLiteral("jsonl-cache")) {
                if (errOut)
                    *errOut = QStringLiteral("Unsupported local.db storage_mode: %1").arg(sm);
                return false;
            }
        }
        if (jsonlExists
            && !metaRows.contains(QStringLiteral("imported_jsonl_sha256"))
            && metaRows.value(QStringLiteral("storage_mode")) != QStringLiteral("sqlite")) {
            if (errOut)
                *errOut = QStringLiteral("Legacy local.jsonl exists; run the pack CLI once to import before editing in the app.");
            return false;
        }
    } else if (jsonlExists) {
        if (errOut)
            *errOut = QStringLiteral("Legacy local.jsonl exists; run the pack CLI once to import before editing in the app.");
        return false;
    }

    if (!master.contains(QStringLiteral("local_entries")) || master.value(QStringLiteral("local_entries")).type != QStringLiteral("table")) {
        if (errOut)
            *errOut = QStringLiteral("local.db missing local_entries table");
        return false;
    }

    QSet<QString> entCols;
    QStringList entPks;
    if (!q.exec("PRAGMA table_info(local_entries)")) {
        if (errOut)
            *errOut = QStringLiteral("Failed inspecting local_entries: %1").arg(q.lastError().text());
        return false;
    }
    while (q.next()) {
        const QString col = q.value(1).toString();
        entCols.insert(col);
        if (q.value(5).toInt() > 0)
            entPks << col;
    }
    bool hasCurrentKind = false;
    bool hasRelCheck = false;
    QString ddlErr;
    if (!validateLocalEntriesDdl(master.value(QStringLiteral("local_entries")).sql, entCols, entPks, &hasCurrentKind, &hasRelCheck, &ddlErr)) {
        if (errOut)
            *errOut = ddlErr.isEmpty() ? QStringLiteral("Refusing local_entries with unrecognized schema or constraints") : ddlErr;
        return false;
    }
    if (!validateLocalEntriesTypesAndActive(db, entCols, errOut))
        return false;

    const bool hasFts = master.contains(QStringLiteral("local_fts"));
    bool ftsDesynced = true;
    if (hasFts) {
        if (master.value(QStringLiteral("local_fts")).type != QStringLiteral("table")
            || normalizeSql(master.value(QStringLiteral("local_fts")).sql)
                != normalizeSql(QString::fromLatin1(kLocalFtsCanonicalSql))) {
            if (errOut)
                *errOut = QStringLiteral("Refusing incompatible or custom local_fts table in local.db");
            return false;
        }
        static const QSet<QString> reqFtsCols = {
            QStringLiteral("title"), QStringLiteral("summary"), QStringLiteral("supersedes"),
            QStringLiteral("tags"), QStringLiteral("body"), QStringLiteral("entry_id"),
        };
        bool okFtsCols = false;
        const QSet<QString> ftsCols = tableColumnSet(db, QStringLiteral("local_fts"), &okFtsCols);
        if (!okFtsCols || ftsCols != reqFtsCols) {
            if (errOut)
                *errOut = QStringLiteral("local_fts columns do not match canonical FTS5 schema");
            return false;
        }
        if (!q.exec("SELECT entry_id FROM local_fts WHERE local_fts MATCH 'probe' LIMIT 0")) {
            if (errOut)
                *errOut = QStringLiteral("local_fts FTS5 probe failed: %1").arg(q.lastError().text());
            return false;
        }
        qint64 ftsCount = -1;
        qint64 activeCount = -2;
        if (q.exec("SELECT count(*) FROM local_fts") && q.next())
            ftsCount = q.value(0).toLongLong();
        if (q.exec("SELECT count(*) FROM local_entries WHERE active = 1") && q.next())
            activeCount = q.value(0).toLongLong();
        bool rowMismatch = false;
        if (q.exec("SELECT 1 FROM local_entries e LEFT JOIN local_fts f "
                   "ON f.rowid = e.rowid AND f.entry_id = e.id "
                   "WHERE e.active = 1 AND f.rowid IS NULL LIMIT 1") && q.next()) {
            rowMismatch = true;
        }
        // Core F78 + UI F87: Detect stale local_fts content with COALESCE NULL parity on both sides.
        bool contentMismatch = false;
        if (!q.exec("SELECT rowid, id, title, COALESCE(summary,''), COALESCE(supersedes,''), COALESCE(tags,''), body "
                    "FROM local_entries WHERE active = 1 "
                    "EXCEPT "
                    "SELECT rowid, entry_id, COALESCE(title,''), COALESCE(summary,''), COALESCE(supersedes,''), COALESCE(tags,''), COALESCE(body,'') "
                    "FROM local_fts LIMIT 1")) {
            if (errOut)
                *errOut = QStringLiteral("Failed verifying local_fts forward content parity: %1").arg(q.lastError().text());
            return false;
        }
        if (q.next())
            contentMismatch = true;
        if (!contentMismatch) {
            if (!q.exec("SELECT rowid, entry_id, COALESCE(title,''), COALESCE(summary,''), COALESCE(supersedes,''), COALESCE(tags,''), COALESCE(body,'') "
                        "FROM local_fts "
                        "EXCEPT "
                        "SELECT rowid, id, title, COALESCE(summary,''), COALESCE(supersedes,''), COALESCE(tags,''), body "
                        "FROM local_entries WHERE active = 1 LIMIT 1")) {
                if (errOut)
                    *errOut = QStringLiteral("Failed verifying local_fts reverse content parity: %1").arg(q.lastError().text());
                return false;
            }
            if (q.next())
                contentMismatch = true;
        }
        ftsDesynced = (ftsCount != activeCount) || rowMismatch || contentMismatch;
    }
    if (ftsDesyncedOut)
        *ftsDesyncedOut = ftsDesynced;

    const bool needsRebuild = !(hasCurrentKind && entCols.contains(QStringLiteral("source_slug"))
                                && entCols.contains(QStringLiteral("relation")) && hasRelCheck);
    if (needsRebuild) {
        if (statusOut)
            *statusOut = QStringLiteral("needs_rebuild");
        return true;
    }
    const bool needsUpgrade = !(hasMeta
                                && hasFts
                                && !ftsDesynced
                                && master.contains(QStringLiteral("idx_local_kind_active"))
                                && master.contains(QStringLiteral("idx_local_source_slug"))
                                && metaRows.value(QStringLiteral("schema_version")) == QStringLiteral("2")
                                && metaRows.value(QStringLiteral("fts_rowid_synced")) == QStringLiteral("1")
                                && metaRows.value(QStringLiteral("storage_mode")) == QStringLiteral("sqlite"));
    if (statusOut)
        *statusOut = needsUpgrade ? QStringLiteral("needs_upgrade") : QStringLiteral("ok");
    return true;
}

bool inspectExistingLocalDbBeforeWal(const QString &dbPath, bool jsonlExists, QString *errOut) {
    if (!QFileInfo::exists(dbPath))
        return true;

    const QString tmpName = QStringLiteral("opinionated_insp_%1").arg(g_connSeq.fetch_add(1));
    bool ok = false;
    {
        QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", tmpName);
        db.setDatabaseName(dbPath);
        db.setConnectOptions("QSQLITE_OPEN_READONLY");
        if (!db.open()) {
            if (errOut)
                *errOut = QStringLiteral("Failed opening local.db for inspection: %1").arg(db.lastError().text());
        } else {
            ok = inspectLocalDbConn(db, jsonlExists, nullptr, errOut);
            db.close();
        }
    }
    QSqlDatabase::removeDatabase(tmpName);
    return ok;
}

}  // namespace

bool Backend::verifyLiveCrossPackOwnershipLocked(const QString &packId, const QString &upstreamDb,
                                                 const QString &localDb, QString *errOut) const {
    if (!revalidateRegistryConnLocked(errOut))
        return false;
    QSqlDatabase db = QSqlDatabase::database(m_regConnName, false);
    if (!db.isOpen()) {
        if (errOut)
            *errOut = QStringLiteral("Registry database is not open");
        return false;
    }
    QList<PackRecord> liveRecords;
    QSqlQuery liveQ(db);
    if (!liveQ.exec("SELECT id, upstream_db, local_db FROM packs")) {
        if (errOut)
            *errOut = QStringLiteral("Failed reading live registry packs under lock: %1").arg(liveQ.lastError().text());
        return false;
    }
    while (liveQ.next()) {
        PackRecord lr;
        lr.id = liveQ.value(0).toString();
        lr.upstreamDb = absoluteNormalizedPath(liveQ.value(1).toString());
        lr.localDb = absoluteNormalizedPath(liveQ.value(2).toString());
        liveRecords << lr;
    }
    const QStringList discoveredUpstreams = collectDiscoverableUpstreamPaths();
    const QString absUp = upstreamDb.isEmpty() ? QString() : absoluteNormalizedPath(upstreamDb);
    const QString absLoc = localDb.isEmpty() ? QString() : absoluteNormalizedPath(localDb);
    for (const PackRecord &lr : liveRecords) {
        if (!lr.upstreamDb.isEmpty()
            && (dbPathsAlias(localDb, lr.upstreamDb, DbFamilyRole::Local, DbFamilyRole::Upstream)
                || (!absLoc.isEmpty() && dbPathsAlias(absLoc, lr.upstreamDb, DbFamilyRole::Local, DbFamilyRole::Upstream)))) {
            if (errOut)
                *errOut = QStringLiteral("Refusing local_db aliased with live upstream_db (%1)").arg(lr.id);
            return false;
        }
    }
    return checkPackPathAliases(packId, upstreamDb, localDb, liveRecords, discoveredUpstreams, m_registryPath, errOut)
        && checkPackPathAliases(packId, absUp, absLoc, liveRecords, discoveredUpstreams, m_registryPath, errOut);
}

bool Backend::ensureLocalSchema(bool refuseIfExists, const QString &expectedDbIdentity) {
    if (m_activePack.localDb.isEmpty()) {
        const QString err = QStringLiteral("No active pack configured; register a pack before using local storage");
        setLastError(err);
        setNotice(err);
        return false;
    }
    const QString absLoc = absoluteNormalizedPath(m_activePack.localDb);
    if (QFileInfo(absLoc).fileName() != QStringLiteral("local.db")) {
        const QString err = QStringLiteral("local_db path must end in local.db: %1").arg(absLoc);
        setLastError(err);
        setNotice(err);
        return false;
    }
    QString aliasErr;
    const QStringList discoveredUpstreams = collectDiscoverableUpstreamPaths();
    if (!checkPackPathAliases(m_activePack.id, m_activePack.upstreamDb, absLoc,
                              m_packRecords, discoveredUpstreams, m_registryPath, &aliasErr)) {
        setLastError(aliasErr);
        setNotice(aliasErr);
        return false;
    }

    if (t_beforeLocalLockAcquireHook) {
        auto hook = std::move(t_beforeLocalLockAcquireHook);
        t_beforeLocalLockAcquireHook = nullptr;
        hook();
    }

    QString err;
    AdvisoryFileLock regLock;
    if (!regLock.lockForRegistry(m_registryPath, &err)) {
        setLastError(err);
        setNotice(err);
        return false;
    }
    if (!verifyLiveCrossPackOwnershipLocked(m_activePack.id, m_activePack.upstreamDb, absLoc, &err)) {
        setLastError(err);
        setNotice(err);
        return false;
    }

    AdvisoryFileLock fileLock;
    if (!fileLock.lockForLocalDb(absLoc, &err)) {
        setLastError(err);
        setNotice(err);
        return false;
    }

    if (refuseIfExists && m_localOpen) {
        const QString msg = QStringLiteral("Local database appeared after draft opened; reload before saving");
        setLastError(msg);
        setNotice(msg);
        return false;
    }

    const QString localDir = QFileInfo(absLoc).path();
    const bool jsonlExists = QFileInfo::exists(localDir + "/local.jsonl");
    if (jsonlExists && !QFileInfo::exists(absLoc)) {
        const QString msg = QStringLiteral("Legacy local.jsonl exists; run the pack CLI once to import before editing in the app.");
        setLastError(msg);
        setNotice(msg);
        return false;
    }

    if (!verifySafeSqliteAndSidecars(absLoc, &err)) {
        setLastError(err);
        setNotice(err);
        return false;
    }

    SafeDirHandle localDirHandle;
    if (!localDirHandle.open(localDir, &err)) {
        setLastError(err);
        setNotice(err);
        return false;
    }
    if (!expectedDbIdentity.isEmpty() && expectedDbIdentity != QLatin1String("__ABSENT__")) {
        struct stat preLockSt {};
        QString statErr;
        if (!localDirHandle.checkFileAt(QStringLiteral("local.db"), false, &preLockSt, &statErr)) {
            const QString msg = QStringLiteral("Local database was replaced while editor was open; reload before saving");
            setLastError(msg);
            setNotice(msg);
            return false;
        }
        const QString liveIdentity = QStringLiteral("%1:%2")
            .arg(static_cast<quint64>(preLockSt.st_dev))
            .arg(static_cast<quint64>(preLockSt.st_ino));
        if (liveIdentity != expectedDbIdentity) {
            const QString msg = QStringLiteral("Local database was replaced while editor was open; reload before saving");
            setLastError(msg);
            setNotice(msg);
            return false;
        }
        if (m_localOpen && (static_cast<quint64>(preLockSt.st_dev) != m_localConnDevIno.first
                            || static_cast<quint64>(preLockSt.st_ino) != m_localConnDevIno.second)) {
            closeActivePackDatabases();
            const QString msg = QStringLiteral("Local database was replaced while editor was open; reload before saving");
            setLastError(msg);
            setNotice(msg);
            return false;
        }
    }
    const uint sidecarMask = snapshotSidecarMask(absLoc);
    bool existedNonempty = false;
    struct stat stOpen {};
    if (!localDirHandle.openOrCreateDbFile(QStringLiteral("local.db"), &existedNonempty, &stOpen, &err, refuseIfExists)) {
        setLastError(err);
        setNotice(err);
        return false;
    }
    if (!expectedDbIdentity.isEmpty() && expectedDbIdentity != QLatin1String("__ABSENT__")) {
        const QString openedIdentity = QStringLiteral("%1:%2")
            .arg(static_cast<quint64>(stOpen.st_dev))
            .arg(static_cast<quint64>(stOpen.st_ino));
        if (openedIdentity != expectedDbIdentity) {
            const QString msg = QStringLiteral("Local database was replaced while editor was open; reload before saving");
            setLastError(msg);
            setNotice(msg);
            return false;
        }
    }
    if (refuseIfExists && !existedNonempty) {
        m_lastCreatedLocalDbIdentity = QStringLiteral("%1:%2")
            .arg(static_cast<quint64>(stOpen.st_dev))
            .arg(static_cast<quint64>(stOpen.st_ino));
    }

    if (existedNonempty && refuseIfExists) {
        const QString msg = QStringLiteral("Local database appeared after draft opened; reload before saving");
        setLastError(msg);
        setNotice(msg);
        return false;
    }

    if (m_localOpen && !verifyExistingSqliteFdAlive(localDirHandle, QStringLiteral("local.db"), stOpen, m_localConnDevIno, &err)) {
        closeActivePackDatabases();
        setLastError(err);
        setNotice(err);
        return false;
    }

    // F8 + F21: inspect structure & JSONL markers BEFORE setting WAL or touching schema.
    if (existedNonempty && !inspectExistingLocalDbBeforeWal(absLoc, jsonlExists, &err)) {
        setLastError(err);
        setNotice(err);
        return false;
    }

    bool newlyOpenedLocal = false;
    if (!m_localOpen) {
        if (QSqlDatabase::contains(m_locConnName))
            QSqlDatabase::removeDatabase(m_locConnName);
        bool beforeSnapOk = false;
        const QHash<int, ProcFdInfo> beforeFds = snapshotProcSelfFds(&beforeSnapOk);
        QSqlDatabase loc = QSqlDatabase::addDatabase("QSQLITE", m_locConnName);
        loc.setDatabaseName(absLoc);
        if (!loc.open()) {
            const QString openErr = QStringLiteral("Failed to open local.db: %1").arg(loc.lastError().text());
            setLastError(openErr);
            setNotice(openErr);
            return false;
        }
        QSqlQuery probe(loc);
        if (!probe.exec("PRAGMA schema_version")) {
            const QString pErr = QStringLiteral("Failed probing local.db schema_version: %1").arg(probe.lastError().text());
            loc.close();
            QSqlDatabase::removeDatabase(m_locConnName);
            setLastError(pErr);
            setNotice(pErr);
            return false;
        }
        bool afterSnapOk = false;
        const QHash<int, ProcFdInfo> afterFds = snapshotProcSelfFds(&afterSnapOk);
        if (!beforeSnapOk || !afterSnapOk) {
            const QString fdErr = QStringLiteral("Failed inspecting /proc/self/fd while opening local.db");
            loc.close();
            QSqlDatabase::removeDatabase(m_locConnName);
            setLastError(fdErr);
            setNotice(fdErr);
            return false;
        }
        if (!verifyNewSqliteFd(beforeFds, afterFds, localDirHandle, QStringLiteral("local.db"), stOpen, &m_localConnDevIno, &err)) {
            loc.close();
            QSqlDatabase::removeDatabase(m_locConnName);
            setLastError(err);
            setNotice(err);
            return false;
        }
        m_localOpen = true;
        newlyOpenedLocal = true;
    } else if (!verifyExistingSqliteFdAlive(localDirHandle, QStringLiteral("local.db"), stOpen, m_localConnDevIno, &err)) {
        closeActivePackDatabases();
        setLastError(err);
        setNotice(err);
        return false;
    }

    QSqlDatabase loc = QSqlDatabase::database(m_locConnName);
    if (!localDirHandle.verifyAfterSqliteOpen(loc, QStringLiteral("local.db"), stOpen, &err)) {
        setLastError(err);
        setNotice(err);
        return false;
    }

    QSqlQuery q(loc);
    if (!q.exec("PRAGMA busy_timeout = 5000") || !q.exec("PRAGMA journal_mode = WAL")) {
        const QString pErr = QStringLiteral("Failed to configure local.db pragmas: %1").arg(q.lastError().text());
        setLastError(pErr);
        setNotice(pErr);
        return false;
    }
    if (!tightenNewSidecarPermissions(absLoc, sidecarMask, &err)
        || !verifyExistingSqliteFdAlive(localDirHandle, QStringLiteral("local.db"), stOpen, m_localConnDevIno, &err)) {
        setLastError(err);
        setNotice(err);
        return false;
    }

    if (!q.exec("BEGIN IMMEDIATE")) {
        const QString txErr = QStringLiteral("Failed to begin migration transaction: %1").arg(q.lastError().text());
        setLastError(txErr);
        setNotice(txErr);
        return false;
    }

    bool committed = false;
    auto rollbackOnFail = qScopeGuard([&] {
        if (!committed)
            QSqlQuery(loc).exec("ROLLBACK");
    });

    auto failSql = [&](const QString &ctx) -> bool {
        const QString msg = QStringLiteral("%1: %2").arg(ctx, q.lastError().text());
        setLastError(msg);
        setNotice(msg);
        return false;
    };

    QString schemaStatus;
    bool inspectedFtsDesynced = false;
    if (!inspectLocalDbConn(loc, jsonlExists, &schemaStatus, &err, &inspectedFtsDesynced)) {
        setLastError(err);
        setNotice(err);
        return false;
    }
    if (schemaStatus == QStringLiteral("ok")) {
        if (!q.exec("COMMIT"))
            return failSql(QStringLiteral("Failed committing local schema check"));
        committed = true;
        if (!tightenNewSidecarPermissions(absLoc, sidecarMask, &err)) {
            setLastError(err);
            setNotice(err);
            return false;
        }
        if (newlyOpenedLocal)
            emit localDbIdentityChanged();
        setLastError({});
        return true;
    }

    if (!q.exec("CREATE TABLE IF NOT EXISTS local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"))
        return failSql(QStringLiteral("Failed creating local_meta"));

    QHash<QString, QString> prevMeta;
    if (!q.exec("SELECT key, value FROM local_meta"))
        return failSql(QStringLiteral("Failed reading local_meta"));
    while (q.next())
        prevMeta.insert(q.value(0).toString(), q.value(1).toString());

    const QString prevSv = prevMeta.value(QStringLiteral("schema_version"));
    bool needFtsRebuild = inspectedFtsDesynced;

    if (schemaStatus == QStringLiteral("initializing")) {
        if (!q.exec(
                "CREATE TABLE local_entries ("
                "  id TEXT PRIMARY KEY,"
                "  kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'env', 'logbook')),"
                "  title TEXT NOT NULL,"
                "  summary TEXT,"
                "  body TEXT NOT NULL,"
                "  tags TEXT,"
                "  supersedes TEXT,"
                "  source_slug TEXT NOT NULL DEFAULT '',"
                "  relation TEXT NOT NULL DEFAULT '' CHECK (relation IN ('', 'override', 'clone', 'note')),"
                "  created_at TEXT NOT NULL,"
                "  updated_at TEXT NOT NULL,"
                "  active INTEGER NOT NULL DEFAULT 1"
                ")")) {
            return failSql(QStringLiteral("Failed creating local_entries"));
        }
        if (!q.exec("SAVEPOINT env_chk")
            || !q.exec("INSERT INTO local_entries(id, kind, title, summary, body, tags, supersedes, source_slug, relation, created_at, updated_at, active) "
                       "VALUES ('__migration_env_probe__', 'env', 'probe', '', 'probe', '', '', '', '', '1970-01-01T00:00:00Z', '1970-01-01T00:00:00Z', 0)")
            || !q.exec("ROLLBACK TO env_chk")
            || !q.exec("RELEASE env_chk")) {
            return failSql(QStringLiteral("Failed verifying env kind CHECK constraint"));
        }
        needFtsRebuild = true;
    } else if (schemaStatus == QStringLiteral("needs_rebuild")) {
        QSet<QString> cols;
        if (!q.exec("PRAGMA table_info(local_entries)"))
            return failSql(QStringLiteral("Failed inspecting local_entries columns"));
        while (q.next())
            cols.insert(q.value(1).toString());

        const QString srcExpr = cols.contains(QStringLiteral("source_slug"))
            ? QStringLiteral("COALESCE(source_slug, '')")
            : QStringLiteral("''");
        const QString relExpr = cols.contains(QStringLiteral("relation"))
            ? QStringLiteral("CASE WHEN relation IN ('', 'override', 'clone', 'note') THEN relation ELSE '' END")
            : QStringLiteral("''");

        // Core F4c: NEVER execute DROP TABLE IF EXISTS local_entries_new! Create fresh table (inspection already verified absence).
        if (!q.exec(
                "CREATE TABLE local_entries_new ("
                "  id TEXT PRIMARY KEY,"
                "  kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'env', 'logbook')),"
                "  title TEXT NOT NULL,"
                "  summary TEXT,"
                "  body TEXT NOT NULL,"
                "  tags TEXT,"
                "  supersedes TEXT,"
                "  source_slug TEXT NOT NULL DEFAULT '',"
                "  relation TEXT NOT NULL DEFAULT '' CHECK (relation IN ('', 'override', 'clone', 'note')),"
                "  created_at TEXT NOT NULL,"
                "  updated_at TEXT NOT NULL,"
                "  active INTEGER NOT NULL DEFAULT 1"
                ")")) {
            return failSql(QStringLiteral("Failed creating local_entries_new"));
        }
        if (!q.exec("SAVEPOINT env_chk")
            || !q.exec("INSERT INTO local_entries_new(id, kind, title, summary, body, tags, supersedes, source_slug, relation, created_at, updated_at, active) "
                       "VALUES ('__migration_env_probe__', 'env', 'probe', '', 'probe', '', '', '', '', '1970-01-01T00:00:00Z', '1970-01-01T00:00:00Z', 0)")
            || !q.exec("ROLLBACK TO env_chk")
            || !q.exec("RELEASE env_chk")) {
            return failSql(QStringLiteral("Failed verifying env kind CHECK constraint"));
        }

        const QString copySql = QStringLiteral(
            "INSERT INTO local_entries_new(rowid, id, kind, title, summary, body, tags, supersedes, source_slug, relation, created_at, updated_at, active) "
            "SELECT rowid, id, kind, title, summary, body, tags, supersedes, %1, %2, created_at, updated_at, active FROM local_entries")
            .arg(srcExpr, relExpr);
        if (!q.exec(copySql))
            return failSql(QStringLiteral("Failed copying legacy local_entries"));
        if (!q.exec("DROP TABLE local_entries"))
            return failSql(QStringLiteral("Failed dropping legacy local_entries"));
        if (!q.exec("ALTER TABLE local_entries_new RENAME TO local_entries"))
            return failSql(QStringLiteral("Failed renaming migrated local_entries"));
        needFtsRebuild = true;
    }

    if (!q.exec("CREATE INDEX IF NOT EXISTS idx_local_kind_active ON local_entries(kind, active)"))
        return failSql(QStringLiteral("Failed creating idx_local_kind_active"));
    if (!q.exec("CREATE INDEX IF NOT EXISTS idx_local_source_slug ON local_entries(source_slug)"))
        return failSql(QStringLiteral("Failed creating idx_local_source_slug"));

    bool hasFts = false;
    if (!q.exec("SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_fts'"))
        return failSql(QStringLiteral("Failed checking local_fts"));
    hasFts = q.next();
    if (!hasFts) {
        if (!q.exec(QString::fromLatin1(kLocalFtsSql)))
            return failSql(QStringLiteral("Failed creating local_fts"));
        needFtsRebuild = true;
    }

    if (!needFtsRebuild) {
        if (prevSv != QStringLiteral("2")
            || prevMeta.value(QStringLiteral("fts_rowid_synced")) != QStringLiteral("1")) {
            needFtsRebuild = true;
        } else {
            if (!q.exec("SELECT 1 FROM local_entries e LEFT JOIN local_fts f "
                        "ON f.rowid = e.rowid AND f.entry_id = e.id "
                        "WHERE e.active = 1 AND f.rowid IS NULL LIMIT 1"))
                return failSql(QStringLiteral("Failed verifying FTS forward rowid alignment"));
            if (q.next()) {
                needFtsRebuild = true;
            } else {
                if (!q.exec("SELECT 1 FROM local_fts f LEFT JOIN local_entries e "
                            "ON e.rowid = f.rowid AND e.id = f.entry_id AND e.active = 1 "
                            "WHERE e.rowid IS NULL LIMIT 1"))
                    return failSql(QStringLiteral("Failed verifying FTS reverse rowid alignment"));
                if (q.next())
                    needFtsRebuild = true;
            }
        }
    }

    if (needFtsRebuild) {
        if (!q.exec("DROP TABLE IF EXISTS local_fts"))
            return failSql(QStringLiteral("Failed dropping stale local_fts before backfill"));
        if (!q.exec(QString::fromLatin1(kLocalFtsSql)))
            return failSql(QStringLiteral("Failed recreating local_fts before backfill"));
        if (!q.exec(
                "INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) "
                "SELECT rowid, title, COALESCE(summary, ''), COALESCE(supersedes, ''), COALESCE(tags, ''), body, id "
                "FROM local_entries WHERE active = 1")) {
            return failSql(QStringLiteral("Failed backfilling local_fts"));
        }
    }

    if (!q.exec("INSERT OR REPLACE INTO local_meta(key, value) VALUES ('schema_version', '2')")
        || !q.exec("INSERT OR REPLACE INTO local_meta(key, value) VALUES ('fts_rowid_synced', '1')")
        || !q.exec("INSERT OR REPLACE INTO local_meta(key, value) VALUES ('storage_mode', 'sqlite')")) {
        return failSql(QStringLiteral("Failed updating local_meta markers"));
    }

    if (!q.exec("COMMIT"))
        return failSql(QStringLiteral("Failed committing local schema migration"));

    committed = true;
    if (!tightenNewSidecarPermissions(absLoc, sidecarMask, &err)) {
        setLastError(err);
        setNotice(err);
        return false;
    }
    if (newlyOpenedLocal)
        emit localDbIdentityChanged();
    setLastError({});
    return true;
}

void Backend::loadUpstreamCategories() {
    m_upstreamCategories.clear();
    m_upstreamCategories << QVariantMap{{"key", ""}, {"label", "All categories"}, {"count", 0}};
    if (!m_upstreamOpen || !m_upstreamHealthy || !m_hasProblems)
        return;

    QSqlDatabase up = QSqlDatabase::database(m_upConnName);
    QSqlQuery q(up);
    int total = 0;
    if (q.exec("SELECT c.key, c.label, count(p.id) FROM categories c "
               "LEFT JOIN problems p ON p.category = c.key "
               "GROUP BY c.key, c.label ORDER BY c.label ASC")) {
        while (q.next()) {
            const int cnt = q.value(2).toInt();
            total += cnt;
            m_upstreamCategories << QVariantMap{
                {"key", q.value(0).toString()},
                {"label", q.value(1).toString()},
                {"count", cnt},
            };
        }
    }
    if (!m_upstreamCategories.isEmpty()) {
        QVariantMap first = m_upstreamCategories[0].toMap();
        first["count"] = total;
        m_upstreamCategories[0] = first;
    }
}

void Backend::loadUpstreamSkillSources() {
    m_upstreamSkillSources.clear();
    if (!m_upstreamOpen || !m_upstreamHealthy || !m_hasSkills)
        return;

    QSqlDatabase up = QSqlDatabase::database(m_upConnName);
    QSqlQuery q(up);
    QMap<QString, QPair<int, int>> prefixCounts;  // prefix -> (skillCount, docCount)
    int unprefixedSkills = 0;
    int unprefixedDocs = 0;
    int totalSkills = 0;
    int totalDocs = 0;
    if (q.exec("SELECT skill_name, count(*) FROM skill_docs GROUP BY skill_name ORDER BY skill_name ASC")) {
        while (q.next()) {
            const QString sk = q.value(0).toString();
            const int dcnt = q.value(1).toInt();
            ++totalSkills;
            totalDocs += dcnt;
            const int sep = sk.indexOf(QLatin1String("--"));
            if (sep > 0) {
                const QString src = sk.left(sep);
                auto &pair = prefixCounts[src];
                pair.first += 1;
                pair.second += dcnt;
            } else {
                ++unprefixedSkills;
                unprefixedDocs += dcnt;
            }
        }
    }
    m_upstreamSkillSources << QVariantMap{
        {"key", ""},
        {"label", QStringLiteral("All sources (%1)").arg(totalSkills)},
        {"count", totalSkills},
        {"docCount", totalDocs},
    };
    for (auto it = prefixCounts.constBegin(); it != prefixCounts.constEnd(); ++it) {
        m_upstreamSkillSources << QVariantMap{
            {"key", it.key()},
            {"label", QStringLiteral("%1 (%2)").arg(it.key()).arg(it.value().first)},
            {"count", it.value().first},
            {"docCount", it.value().second},
        };
    }
    if (!prefixCounts.isEmpty() && unprefixedSkills > 0) {
        m_upstreamSkillSources << QVariantMap{
            {"key", QStringLiteral("__none__")},
            {"label", QStringLiteral("Other (%1)").arg(unprefixedSkills)},
            {"count", unprefixedSkills},
            {"docCount", unprefixedDocs},
        };
    }
}

void Backend::loadUpstreamSkillTiers() {
    m_upstreamSkillTiers.clear();
    m_upstreamSkillTierBySlug.clear();
    if (!m_upstreamOpen || !m_upstreamHealthy || !m_hasSkills)
        return;

    const QString manifestPath = QFileInfo(m_activePack.upstreamDb).dir().filePath(QStringLiteral("snapshot-manifest.json"));
    const QFileInfo fi(manifestPath);
    if (!fi.exists() || !fi.isFile() || fi.isSymLink() || fi.size() <= 0 || fi.size() > 16 * 1024 * 1024)
        return;

    QFile f(manifestPath);
    if (!f.open(QIODevice::ReadOnly))
        return;
    const QJsonDocument doc = QJsonDocument::fromJson(f.read(16 * 1024 * 1024 + 1));
    if (!doc.isObject())
        return;
    const QJsonObject obj = doc.object();
    if (obj.value(QStringLiteral("pack_id")).toString() != m_activePack.id)
        return;

    static const QSet<QString> kValidTiers = {
        QStringLiteral("user-actionable"),
        QStringLiteral("os-stock"),
        QStringLiteral("plugin-managed"),
        QStringLiteral("vendor-builtin"),
        QStringLiteral("managed-opinionated"),
    };
    const QJsonArray skillsArr = obj.value(QStringLiteral("skills")).toArray();
    for (const QJsonValue &val : skillsArr) {
        if (!val.isObject())
            continue;
        const QJsonObject sObj = val.toObject();
        const QString slug = sObj.value(QStringLiteral("slug")).toString();
        const QString tier = sObj.value(QStringLiteral("tier")).toString();
        if (!slug.isEmpty() && kValidTiers.contains(tier))
            m_upstreamSkillTierBySlug.insert(slug, tier);
    }
    if (m_upstreamSkillTierBySlug.isEmpty())
        return;

    QSqlDatabase up = QSqlDatabase::database(m_upConnName);
    QSqlQuery q(up);
    QHash<QString, int> tierCounts;
    int untieredCount = 0;
    int totalSkills = 0;
    if (q.exec("SELECT name FROM skills")) {
        while (q.next()) {
            ++totalSkills;
            const QString tier = m_upstreamSkillTierBySlug.value(q.value(0).toString());
            if (tier.isEmpty())
                ++untieredCount;
            else
                tierCounts[tier] += 1;
        }
    }
    if (tierCounts.isEmpty())
        return;

    m_upstreamSkillTiers << QVariantMap{
        {"key", ""},
        {"label", QStringLiteral("All tiers (%1)").arg(totalSkills)},
        {"count", totalSkills},
    };
    static const QList<QPair<QString, QString>> kOrderedTiers = {
        {QStringLiteral("user-actionable"), QStringLiteral("User (%1)")},
        {QStringLiteral("os-stock"), QStringLiteral("OS Stock (%1)")},
        {QStringLiteral("plugin-managed"), QStringLiteral("Plugin (%1)")},
        {QStringLiteral("vendor-builtin"), QStringLiteral("Vendor (%1)")},
        {QStringLiteral("managed-opinionated"), QStringLiteral("Managed (%1)")},
    };
    for (const auto &entry : kOrderedTiers) {
        const int cnt = tierCounts.value(entry.first, 0);
        if (cnt > 0) {
            m_upstreamSkillTiers << QVariantMap{
                {"key", entry.first},
                {"label", entry.second.arg(cnt)},
                {"count", cnt},
            };
        }
    }
    if (untieredCount > 0) {
        m_upstreamSkillTiers << QVariantMap{
            {"key", QStringLiteral("__none__")},
            {"label", QStringLiteral("Untiered (%1)").arg(untieredCount)},
            {"count", untieredCount},
        };
    }
}

void Backend::setUpstreamSection(const QString &section) {
    if (m_upstreamSection == section)
        return;
    m_upstreamSection = section;
    m_selectedUpstreamId.clear();
    emit upstreamFilterChanged();
    reloadUpstreamList();
}

void Backend::setUpstreamSearch(const QString &query) {
    if (m_upstreamSearch == query)
        return;
    m_upstreamSearch = query;
    emit upstreamFilterChanged();
    reloadUpstreamList();
}

void Backend::setUpstreamCategory(const QString &category) {
    if (m_upstreamCategory == category)
        return;
    m_upstreamCategory = category;
    emit upstreamFilterChanged();
    reloadUpstreamList();
}

void Backend::setUpstreamStatusFilter(const QString &status) {
    if (m_upstreamStatusFilter == status)
        return;
    m_upstreamStatusFilter = status;
    emit upstreamFilterChanged();
    reloadUpstreamList();
}

void Backend::setUpstreamSkillSource(const QString &source) {
    if (m_upstreamSkillSource == source)
        return;
    m_upstreamSkillSource = source;
    emit upstreamFilterChanged();
    reloadUpstreamList();
}

void Backend::setUpstreamSkillTier(const QString &tier) {
    if (m_upstreamSkillTier == tier)
        return;
    m_upstreamSkillTier = tier;
    emit upstreamFilterChanged();
    reloadUpstreamList();
}

void Backend::setUpstreamSkillDocFilter(const QString &docFilter) {
    if (m_upstreamSkillDocFilter == docFilter)
        return;
    m_upstreamSkillDocFilter = docFilter;
    emit upstreamFilterChanged();
    reloadUpstreamList();
}

QString Backend::buildFtsExpr(const QString &raw, bool requireAll) const {
    const QStringList toks = queryTokens(raw);
    if (toks.isEmpty())
        return {};
    QStringList quoted;
    for (QString t : toks) {
        t.replace('"', "\"\"");
        quoted << ('"' + t + '"');
    }
    return quoted.join(requireAll ? " AND " : " OR ");
}

void Backend::reloadUpstreamList() {
    m_upstreamItems.clear();
    m_upstreamTotalCount = 0;
    if (!m_upstreamOpen || !m_upstreamHealthy) {
        m_selectedUpstreamId.clear();
        emit upstreamListChanged();
        loadSelectedUpstreamDetail();
        return;
    }

    QSqlDatabase up = QSqlDatabase::database(m_upConnName);
    QSqlQuery q(up);

    // Preload set of linked upstream slugs so list rows show a subtle link badge.
    QSet<QString> linkedSlugs;
    if (m_localOpen) {
        QSqlDatabase loc = QSqlDatabase::database(m_locConnName);
        QSqlQuery lq(loc);
        if (lq.exec("SELECT DISTINCT source_slug FROM local_entries WHERE active = 1 AND source_slug != ''")) {
            while (lq.next()) {
                const QString s = lq.value(0).toString();
                linkedSlugs.insert(s);
                if (s.startsWith("corpus:"))
                    linkedSlugs.insert(s.mid(7));
            }
        }
    }

    if (m_upstreamSection == "corpus" && m_hasProblems) {
        const QString ftsAnd = buildFtsExpr(m_upstreamSearch, true);
        const QString ftsOr = buildFtsExpr(m_upstreamSearch, false);

        auto runQuery = [&](const QString &matchExpr, QSet<QString> &seen) {
            QStringList where;
            QVariantList binds;
            QString sql;
            if (!matchExpr.isEmpty()) {
                sql = "SELECT p.slug, p.title, p.category, p.severity, p.audit_status, p.danger, p.checked_against, p.symptom "
                      "FROM problems_fts f JOIN problems p ON p.id = f.problem_id "
                      "WHERE problems_fts MATCH ? ";
                binds << matchExpr;
            } else {
                sql = "SELECT p.slug, p.title, p.category, p.severity, p.audit_status, p.danger, p.checked_against, p.symptom "
                      "FROM problems p ";
            }
            if (!m_upstreamCategory.isEmpty()) {
                where << "p.category = ?";
                binds << m_upstreamCategory;
            }
            if (m_upstreamStatusFilter == "danger") {
                where << "p.danger IS NOT NULL AND p.danger != ''";
            } else if (m_upstreamStatusFilter == "unaudited") {
                where << "p.audit_status IN ('unaudited', 'gapfill-unaudited')";
            } else if (!m_upstreamStatusFilter.isEmpty()) {
                where << "p.audit_status = ?";
                binds << m_upstreamStatusFilter;
            }
            if (!where.isEmpty())
                sql += (!matchExpr.isEmpty() ? " AND " : " WHERE ") + where.join(" AND ");
            sql += !matchExpr.isEmpty()
                       ? " ORDER BY bm25(problems_fts, 10.0, 6.0, 3.0, 0.7, 2.0) LIMIT 120"
                       : " ORDER BY CASE p.severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END, p.slug ASC LIMIT 250";

            QSqlQuery cq(up);
            cq.prepare(sql);
            for (const QVariant &b : binds)
                cq.addBindValue(b);
            if (!cq.exec())
                return;
            while (cq.next()) {
                const QString slug = cq.value(0).toString();
                if (seen.contains(slug))
                    continue;
                seen.insert(slug);
                const QString title = cq.value(1).toString();
                const QString symptom = cq.value(7).toString();
                m_upstreamItems << QVariantMap{
                    {"id", "corpus:" + slug},
                    {"slug", slug},
                    {"title", title.isEmpty() ? firstNonEmptyLine(symptom, 80) : title},
                    {"subtitle", cq.value(2).toString()},
                    {"severity", cq.value(3).toString()},
                    {"auditStatus", cq.value(4).toString()},
                    {"hasDanger", !cq.value(5).toString().isEmpty()},
                    {"checkedAgainst", cq.value(6).toString()},
                    {"hasLocalLink", linkedSlugs.contains(slug)},
                    {"kind", "corpus"},
                };
            }
        };

        QSet<QString> seen;
        if (!ftsAnd.isEmpty()) {
            runQuery(ftsAnd, seen);
            if (m_upstreamItems.size() < 40 && ftsOr != ftsAnd)
                runQuery(ftsOr, seen);
        } else {
            runQuery({}, seen);
        }
        QSqlQuery totalQ(up);
        if (totalQ.exec("SELECT count(*) FROM problems") && totalQ.next())
            m_upstreamTotalCount = totalQ.value(0).toInt();
    } else if (m_upstreamSection == "skills" && m_hasSkills) {
        const QString searchLow = m_upstreamSearch.trimmed().toLower();
        QSet<QString> ftsDocKeys;
        if (!searchLow.isEmpty()) {
            const QString ftsAnd = buildFtsExpr(m_upstreamSearch, true);
            const QString ftsOr = buildFtsExpr(m_upstreamSearch, false);
            auto runSkillFts = [&](const QString &expr) {
                if (expr.isEmpty())
                    return;
                QSqlQuery fq(up);
                if (!fq.prepare(QStringLiteral(
                        "SELECT DISTINCT skill_name, filename FROM skill_sections_fts WHERE skill_sections_fts MATCH ? LIMIT 400"))) {
                    return;
                }
                fq.addBindValue(expr);
                if (!fq.exec())
                    return;
                while (fq.next())
                    ftsDocKeys.insert(fq.value(0).toString() + QLatin1Char('/') + fq.value(1).toString());
            };
            runSkillFts(ftsAnd);
            if (ftsDocKeys.isEmpty() && ftsOr != ftsAnd)
                runSkillFts(ftsOr);
        }

        QVariantList metaHits;
        QVariantList bodyHits;
        int totalDocs = 0;
        if (q.exec("SELECT d.skill_name, d.filename, length(d.body), s.description "
                   "FROM skill_docs d JOIN skills s ON s.name = d.skill_name "
                   "ORDER BY d.skill_name ASC, CASE WHEN d.filename='SKILL.md' THEN 0 ELSE 1 END, d.filename ASC")) {
            while (q.next()) {
                ++totalDocs;
                const QString sk = q.value(0).toString();
                const QString fn = q.value(1).toString();
                const int len = q.value(2).toInt();
                const QString desc = q.value(3).toString();
                const QString fullId = QStringLiteral("skill:%1/%2").arg(sk, fn);
                const QString tier = m_upstreamSkillTierBySlug.value(sk);
                const int sep = sk.indexOf(QLatin1String("--"));
                const QString src = sep > 0 ? sk.left(sep) : QString();
                if (!m_upstreamSkillSource.isEmpty()) {
                    if (m_upstreamSkillSource == QLatin1String("__none__")) {
                        if (sep > 0)
                            continue;
                    } else if (!sk.startsWith(m_upstreamSkillSource + QLatin1String("--"))) {
                        continue;
                    }
                }
                if (!m_upstreamSkillTier.isEmpty()) {
                    if (m_upstreamSkillTier == QLatin1String("__none__")) {
                        if (!tier.isEmpty())
                            continue;
                    } else if (tier != m_upstreamSkillTier) {
                        continue;
                    }
                }
                const bool isLinked = linkedSlugs.contains(fullId) || linkedSlugs.contains(QStringLiteral("skill:") + sk);
                if (m_upstreamSkillDocFilter == QLatin1String("skill_md") && fn != QLatin1String("SKILL.md"))
                    continue;
                if (m_upstreamSkillDocFilter == QLatin1String("linked") && !isLinked)
                    continue;

                const bool metaMatch = searchLow.isEmpty()
                    || sk.toLower().contains(searchLow)
                    || fn.toLower().contains(searchLow)
                    || desc.toLower().contains(searchLow);
                const bool bodyMatch = !searchLow.isEmpty() && ftsDocKeys.contains(sk + QLatin1Char('/') + fn);
                if (!metaMatch && !bodyMatch)
                    continue;

                const QString kb = QString::number(len / 1024.0, 'f', 1);
                const QVariantMap rowItem{
                    {"id", fullId},
                    {"slug", fullId},
                    {"title", QStringLiteral("%1 / %2").arg(sk, fn)},
                    {"subtitle", src.isEmpty() ? QStringLiteral("%1 KB").arg(kb) : QStringLiteral("%1 · %2 KB").arg(src, kb)},
                    {"source", src},
                    {"tier", tier},
                    {"severity", ""},
                    {"auditStatus", "ok"},
                    {"hasDanger", false},
                    {"checkedAgainst", ""},
                    {"hasLocalLink", isLinked},
                    {"kind", "skill"},
                };
                if (metaMatch)
                    metaHits << rowItem;
                else
                    bodyHits << rowItem;
            }
        }
        m_upstreamItems = metaHits + bodyHits;
        m_upstreamTotalCount = totalDocs;
    } else if (m_upstreamSection == "assets" && m_hasAssets) {
        const QString searchLow = m_upstreamSearch.trimmed().toLower();
        if (q.exec("SELECT name, skill_name, filename, mode, size, sha256 FROM assets ORDER BY name ASC")) {
            while (q.next()) {
                const QString name = q.value(0).toString();
                if (!searchLow.isEmpty() && !name.toLower().contains(searchLow))
                    continue;
                m_upstreamItems << QVariantMap{
                    {"id", "asset:" + name},
                    {"slug", "asset:" + name},
                    {"title", name},
                    {"subtitle", QStringLiteral("%1 B · %2").arg(q.value(4).toInt()).arg(q.value(5).toString().left(12))},
                    {"severity", ""},
                    {"auditStatus", "ok"},
                    {"hasDanger", false},
                    {"checkedAgainst", ""},
                    {"hasLocalLink", false},
                    {"kind", "asset"},
                };
            }
        }
        m_upstreamTotalCount = m_upstreamItems.size();
    }

    // Preserve selection if still visible; if a direct corpus slug was requested beyond the 250-row cap, fetch it directly.
    bool stillPresent = false;
    for (const QVariant &v : m_upstreamItems) {
        if (v.toMap().value("id").toString() == m_selectedUpstreamId) {
            stillPresent = true;
            break;
        }
    }
    if (!stillPresent && m_upstreamSection == "corpus" && m_hasProblems
        && m_selectedUpstreamId.startsWith("corpus:") && m_upstreamSearch.isEmpty()
        && m_upstreamCategory.isEmpty() && m_upstreamStatusFilter.isEmpty()) {
        const QString targetSlug = m_selectedUpstreamId.mid(7);
        QSqlQuery exactQ(up);
        exactQ.prepare("SELECT slug, title, category, severity, audit_status, danger, checked_against, symptom "
                       "FROM problems WHERE slug = ?");
        exactQ.addBindValue(targetSlug);
        if (exactQ.exec() && exactQ.next()) {
            const QString title = exactQ.value(1).toString();
            const QString symptom = exactQ.value(7).toString();
            m_upstreamItems.prepend(QVariantMap{
                {"id", "corpus:" + targetSlug},
                {"slug", targetSlug},
                {"title", title.isEmpty() ? firstNonEmptyLine(symptom, 80) : title},
                {"subtitle", exactQ.value(2).toString()},
                {"severity", exactQ.value(3).toString()},
                {"auditStatus", exactQ.value(4).toString()},
                {"hasDanger", !exactQ.value(5).toString().isEmpty()},
                {"checkedAgainst", exactQ.value(6).toString()},
                {"hasLocalLink", linkedSlugs.contains(targetSlug)},
                {"kind", "corpus"},
            });
            stillPresent = true;
        }
    }
    if (!stillPresent)
        m_selectedUpstreamId = m_upstreamItems.isEmpty() ? QString() : m_upstreamItems.first().toMap().value("id").toString();

    emit upstreamListChanged();
    loadSelectedUpstreamDetail();
}

void Backend::selectUpstream(const QString &itemId) {
    if (m_selectedUpstreamId == itemId && !m_selectedUpstream.isEmpty())
        return;
    m_selectedUpstreamId = itemId;
    loadSelectedUpstreamDetail();
}

bool Backend::openUpstreamBySlug(const QString &slug) {
    const QString s = slug.trimmed();
    if (s.isEmpty() || !m_upstreamOpen || !m_upstreamHealthy)
        return false;

    QSqlDatabase up = QSqlDatabase::database(m_upConnName);
    auto openSkillDoc = [&](const QString &sk, const QString &fnOpt) -> bool {
        if (!m_hasSkills)
            return false;
        QString chosenFn = fnOpt;
        if (chosenFn.isEmpty()) {
            QSqlQuery q(up);
            q.prepare("SELECT filename FROM skill_docs WHERE skill_name = ? "
                      "ORDER BY (filename = 'SKILL.md') DESC, filename ASC LIMIT 1");
            q.addBindValue(sk);
            if (!q.exec() || !q.next())
                return false;
            chosenFn = q.value(0).toString();
        } else {
            QSqlQuery q(up);
            q.prepare("SELECT 1 FROM skill_docs WHERE skill_name = ? AND filename = ? LIMIT 1");
            q.addBindValue(sk);
            q.addBindValue(chosenFn);
            if (!q.exec() || !q.next())
                return false;
        }
        m_upstreamSection = QStringLiteral("skills");
        m_upstreamSearch.clear();
        m_upstreamSkillSource.clear();
        m_upstreamSkillTier.clear();
        m_upstreamSkillDocFilter.clear();
        m_selectedUpstreamId = QStringLiteral("skill:%1/%2").arg(sk, chosenFn);
        emit upstreamFilterChanged();
        reloadUpstreamList();
        return m_selectedUpstream.value("id").toString() == m_selectedUpstreamId;
    };

    auto openProblemSlug = [&](const QString &probSlug) -> bool {
        if (!m_hasProblems)
            return false;
        m_upstreamSection = QStringLiteral("corpus");
        m_upstreamCategory.clear();
        m_upstreamStatusFilter.clear();
        m_upstreamSearch.clear();
        m_selectedUpstreamId = QStringLiteral("corpus:") + probSlug;
        emit upstreamFilterChanged();
        reloadUpstreamList();
        return m_selectedUpstream.value("slug").toString() == probSlug;
    };

    auto openAssetName = [&](const QString &assetName) -> bool {
        if (!m_hasAssets)
            return false;
        m_upstreamSection = QStringLiteral("assets");
        m_upstreamSearch.clear();
        m_selectedUpstreamId = QStringLiteral("asset:") + assetName;
        emit upstreamFilterChanged();
        reloadUpstreamList();
        return m_selectedUpstream.value("id").toString() == m_selectedUpstreamId;
    };

    if (s.startsWith(QStringLiteral("skill:"))) {
        // F101: Builder-generated section IDs start with 'skill:' (e.g. skill:omarchy#overview); check skill_sections first.
        if (m_hasSkills) {
            QSqlQuery sq(up);
            sq.prepare("SELECT skill_name, filename FROM skill_sections WHERE section_id = ? LIMIT 1");
            sq.addBindValue(s);
            if (sq.exec() && sq.next())
                return openSkillDoc(sq.value(0).toString(), sq.value(1).toString());
        }
        const QString rest = s.mid(6);
        const int slash = rest.indexOf('/');
        return openSkillDoc(slash >= 0 ? rest.left(slash) : rest,
                            slash >= 0 ? rest.mid(slash + 1) : QString());
    }

    if (s.startsWith(QStringLiteral("asset:"))) {
        if (!m_hasAssets)
            return false;
        const QString name = s.mid(6);
        QSqlQuery q(up);
        q.prepare("SELECT 1 FROM assets WHERE name = ? LIMIT 1");
        q.addBindValue(name);
        if (!q.exec() || !q.next())
            return false;
        return openAssetName(name);
    }

    if (s.startsWith(QStringLiteral("corpus:"))) {
        if (!m_hasProblems)
            return false;
        QSqlQuery q(up);
        q.prepare("SELECT 1 FROM problems WHERE slug = ? LIMIT 1");
        q.addBindValue(s);
        if (q.exec() && q.next())
            return openProblemSlug(s);
        const QString stripped = s.mid(7);
        q.prepare("SELECT 1 FROM problems WHERE slug = ? LIMIT 1");
        q.addBindValue(stripped);
        if (q.exec() && q.next())
            return openProblemSlug(stripped);
        return false;
    }

    // F101: Unprefixed manual source slugs prefer an existing problem match (preserving legacy problem priority)
    // and otherwise resolve unambiguous single-table matches across skills, skill_sections, and assets.
    QSet<QString> tables;
    {
        QSqlQuery tq(up);
        if (tq.exec("SELECT name FROM sqlite_master WHERE type='table'")) {
            while (tq.next())
                tables.insert(tq.value(0).toString());
        }
    }

    if (m_hasProblems && tables.contains(QStringLiteral("problems"))) {
        QSqlQuery q(up);
        q.prepare("SELECT 1 FROM problems WHERE slug = ? LIMIT 1");
        q.addBindValue(s);
        if (q.exec() && q.next())
            return openProblemSlug(s);
    }

    int matchCount = 0;
    QString matchedKind;
    QString matchedA;
    QString matchedB;

    if (m_hasSkills && tables.contains(QStringLiteral("skills"))) {
        QSqlQuery q(up);
        q.prepare("SELECT 1 FROM skills WHERE name = ? LIMIT 1");
        q.addBindValue(s);
        if (q.exec() && q.next()) {
            ++matchCount;
            matchedKind = QStringLiteral("skill");
            matchedA = s;
        }
    }
    if (m_hasSkills && tables.contains(QStringLiteral("skill_sections"))) {
        QSqlQuery q(up);
        q.prepare("SELECT skill_name, filename FROM skill_sections WHERE section_id = ? LIMIT 1");
        q.addBindValue(s);
        if (q.exec() && q.next()) {
            ++matchCount;
            matchedKind = QStringLiteral("section");
            matchedA = q.value(0).toString();
            matchedB = q.value(1).toString();
        }
    }
    if (m_hasAssets && tables.contains(QStringLiteral("assets"))) {
        QSqlQuery q(up);
        q.prepare("SELECT 1 FROM assets WHERE name = ? LIMIT 1");
        q.addBindValue(s);
        if (q.exec() && q.next()) {
            ++matchCount;
            matchedKind = QStringLiteral("asset");
            matchedA = s;
        }
    }

    if (matchCount != 1)
        return false;
    if (matchedKind == QLatin1String("skill"))
        return openSkillDoc(matchedA, {});
    if (matchedKind == QLatin1String("section"))
        return openSkillDoc(matchedA, matchedB);
    if (matchedKind == QLatin1String("asset"))
        return openAssetName(matchedA);
    return false;
}

QVariantList Backend::linkedLocalEntriesFor(const QString &slug) const {
    QVariantList out;
    if (!m_localOpen || slug.isEmpty())
        return out;
    QSqlDatabase loc = QSqlDatabase::database(m_locConnName);
    QSqlQuery q(loc);
    q.prepare("SELECT id, kind, relation, title, active FROM local_entries "
              "WHERE source_slug IN (?, ?) ORDER BY active DESC, kind ASC, id ASC");
    q.addBindValue(slug);
    q.addBindValue("corpus:" + slug);
    if (q.exec()) {
        while (q.next()) {
            out << QVariantMap{
                {"id", q.value(0).toString()},
                {"kind", q.value(1).toString()},
                {"relation", q.value(2).toString()},
                {"title", q.value(3).toString()},
                {"active", q.value(4).toInt() != 0},
            };
        }
    }
    return out;
}

void Backend::loadSelectedUpstreamDetail() {
    m_selectedUpstream.clear();
    if (!m_upstreamOpen || !m_upstreamHealthy || m_selectedUpstreamId.isEmpty()) {
        emit selectedUpstreamChanged();
        return;
    }

    QSqlDatabase up = QSqlDatabase::database(m_upConnName);
    if (m_selectedUpstreamId.startsWith("corpus:") && m_hasProblems) {
        const QString slug = m_selectedUpstreamId.mid(7);
        QSqlQuery q(up);
        q.prepare("SELECT id, slug, title, category, symptom, cause, fix, verify, severity, "
                  "frequency, danger, audit_status, audit_confidence, audit_note, cause_reconciled, checked_against "
                  "FROM problems WHERE slug = ?");
        q.addBindValue(slug);
        if (q.exec() && q.next()) {
            const int pid = q.value(0).toInt();
            QStringList tags;
            QSqlQuery tq(up);
            tq.prepare("SELECT tag FROM problem_tags WHERE problem_id = ? ORDER BY tag ASC");
            tq.addBindValue(pid);
            if (tq.exec()) {
                while (tq.next())
                    tags << tq.value(0).toString();
            }
            QStringList sources;
            QSqlQuery sq(up);
            sq.prepare("SELECT url FROM problem_sources WHERE problem_id = ?");
            sq.addBindValue(pid);
            if (sq.exec()) {
                while (sq.next())
                    sources << sq.value(0).toString();
            }
            m_selectedUpstream = QVariantMap{
                {"id", m_selectedUpstreamId},
                {"kind", "corpus"},
                {"slug", slug},
                {"title", q.value(2).toString().isEmpty() ? slug : q.value(2).toString()},
                {"category", q.value(3).toString()},
                {"symptom", q.value(4).toString()},
                {"cause", q.value(5).toString()},
                {"fix", q.value(6).toString()},
                {"verify", q.value(7).toString()},
                {"severity", q.value(8).toString()},
                {"frequency", q.value(9).toString()},
                {"danger", q.value(10).toString()},
                {"auditStatus", q.value(11).toString()},
                {"auditConfidence", q.value(12).toString()},
                {"auditNote", q.value(13).toString()},
                {"causeReconciled", q.value(14).toString()},
                {"checkedAgainst", q.value(15).toString()},
                {"tags", tags.join(", ")},
                {"sources", sources},
                {"linkedLocal", linkedLocalEntriesFor(slug)},
            };
        }
    } else if (m_selectedUpstreamId.startsWith("skill:") && m_hasSkills) {
        const QString rest = m_selectedUpstreamId.mid(6);
        const int slash = rest.indexOf('/');
        const QString sk = slash >= 0 ? rest.left(slash) : rest;
        const QString fn = slash >= 0 ? rest.mid(slash + 1) : QStringLiteral("SKILL.md");
        QSqlQuery q(up);
        q.prepare("SELECT d.skill_name, d.filename, d.body, s.description "
                  "FROM skill_docs d JOIN skills s ON s.name = d.skill_name "
                  "WHERE d.skill_name = ? AND d.filename = ?");
        q.addBindValue(sk);
        q.addBindValue(fn);
        if (q.exec() && q.next()) {
            m_selectedUpstream = QVariantMap{
                {"id", m_selectedUpstreamId},
                {"kind", "skill"},
                {"slug", m_selectedUpstreamId},
                {"title", QStringLiteral("%1 / %2").arg(sk, fn)},
                {"category", sk},
                {"tier", m_upstreamSkillTierBySlug.value(sk)},
                {"description", q.value(3).toString()},
                {"body", q.value(2).toString()},
                {"linkedLocal", linkedLocalEntriesFor(m_selectedUpstreamId)},
            };
        }
    } else if (m_selectedUpstreamId.startsWith("asset:") && m_hasAssets) {
        const QString name = m_selectedUpstreamId.mid(6);
        QSqlQuery q(up);
        q.prepare("SELECT name, skill_name, filename, mode, size, sha256, content FROM assets WHERE name = ?");
        q.addBindValue(name);
        if (q.exec() && q.next()) {
            const QByteArray raw = q.value(6).toByteArray();
            const QString preview = QString::fromUtf8(raw.left(12000));
            m_selectedUpstream = QVariantMap{
                {"id", m_selectedUpstreamId},
                {"kind", "asset"},
                {"slug", m_selectedUpstreamId},
                {"title", name},
                {"category", q.value(1).toString()},
                {"mode", QString::number(q.value(3).toInt(), 8)},
                {"sizeBytes", q.value(4).toInt()},
                {"sha256", q.value(5).toString()},
                {"body", preview + (raw.size() > 12000 ? "\n\n... (truncated preview)" : "")},
                {"linkedLocal", QVariantList{}},
            };
        }
    }

    emit selectedUpstreamChanged();
}

QVariantMap Backend::draftFromUpstream(const QString &itemId, const QString &mode) const {
    if (!m_upstreamHealthy || !verifyActiveUpstreamReady())
        return {};
    QVariantMap src = (itemId == m_selectedUpstreamId) ? m_selectedUpstream : QVariantMap{};
    if (src.isEmpty())
        return {};

    const QString slug = src.value("slug").toString();
    const QString upTitle = src.value("title").toString();
    const QString upKind = src.value("kind").toString();
    const QString sourceType = (upKind == QLatin1String("corpus"))
        ? QStringLiteral("problem")
        : ((upKind == QLatin1String("skill") || upKind == QLatin1String("section") || upKind == QLatin1String("asset"))
               ? upKind
               : QString());
    const QString cleanMode = mode.trimmed().toLower();

    if (cleanMode == "override") {
        QString body;
        if (upKind == "corpus") {
            body = QStringLiteral("Upstream advice (%1):\n%2\n\nOn this machine:\n")
                       .arg(slug, firstNonEmptyLine(src.value("fix").toString(), 200));
        } else {
            body = QStringLiteral("Overrides upstream guidance from %1.\n\nOn this machine:\n").arg(slug);
        }
        return QVariantMap{
            {"id", "override-" + slugify(slug).left(32)},
            {"kind", "override"},
            {"title", "Override: " + upTitle},
            {"summary", "Local override linked to " + slug},
            {"body", body},
            {"tags", normalizeTags(QStringLiteral("override %1").arg(src.value("category").toString()))},
            {"supersedes", slug},
            {"sourceSlug", slug},
            {"sourceType", sourceType},
            {"relation", "override"},
        };
    }

    if (cleanMode == "note") {
        const QString day = QDateTime::currentDateTimeUtc().toString("yyyy-MM-dd");
        return QVariantMap{
            {"id", QStringLiteral("log-%1-%2").arg(day, slugify(slug).left(24))},
            {"kind", "logbook"},
            {"title", "Note: " + upTitle},
            {"summary", "Local note linked to " + slug},
            {"body", QStringLiteral("Reference: %1\n\nApplied / observed on this machine:\n").arg(slug)},
            {"tags", normalizeTags(QStringLiteral("logbook note %1").arg(src.value("category").toString()))},
            {"supersedes", ""},
            {"sourceSlug", slug},
            {"sourceType", sourceType},
            {"relation", "note"},
        };
    }

    // Clone mode: copy upstream record or skill doc into a local editable entry.
    QString body;
    QString summary;
    if (upKind == "corpus") {
        QStringList parts;
        const QString symptom = src.value("symptom").toString();
        const QString cause = src.value("cause").toString();
        const QString danger = src.value("danger").toString().trimmed();
        const QString auditStatus = src.value("auditStatus").toString().trimmed();
        const QString auditConf = src.value("auditConfidence").toString().trimmed();
        const QString auditNote = src.value("auditNote").toString().trimmed();
        const QString causeRec = src.value("causeReconciled").toString().trimmed();
        const QString checkedAgainst = src.value("checkedAgainst").toString().trimmed();
        const QString fix = src.value("fix").toString();
        const QString verify = src.value("verify").toString();
        const QStringList sources = src.value("sources").toStringList();

        parts << ("SYMPTOM\n" + symptom);
        if (!cause.isEmpty())
            parts << ("CAUSE\n" + cause);

        QStringList auditLines;
        if (!auditStatus.isEmpty())
            auditLines << QStringLiteral("status: %1").arg(auditStatus);
        if (!auditConf.isEmpty())
            auditLines << QStringLiteral("confidence: %1").arg(auditConf);
        if (!checkedAgainst.isEmpty())
            auditLines << QStringLiteral("checked_against: %1").arg(checkedAgainst);
        if (!causeRec.isEmpty())
            auditLines << QStringLiteral("cause_reconciled: %1").arg(causeRec);
        if (!auditNote.isEmpty())
            auditLines << QStringLiteral("note: %1").arg(auditNote);
        if (!auditLines.isEmpty())
            parts << ("AUDIT\n" + auditLines.join('\n'));

        if (!danger.isEmpty())
            parts << ("DANGER\n" + danger);
        parts << ("FIX\n" + fix);
        if (!verify.isEmpty())
            parts << ("VERIFY\n" + verify);
        if (!sources.isEmpty()) {
            QStringList srcLines;
            for (const QString &u : sources) {
                if (!u.trimmed().isEmpty())
                    srcLines << ("- " + u.trimmed());
            }
            if (!srcLines.isEmpty())
                parts << ("SOURCES\n" + srcLines.join('\n'));
        }
        body = parts.join("\n\n");
        if (!danger.isEmpty()) {
            summary = QStringLiteral("[DANGER] %1 | %2")
                          .arg(firstNonEmptyLine(danger, 60), firstNonEmptyLine(symptom, 68))
                          .left(140);
        } else {
            summary = firstNonEmptyLine(symptom, 140);
        }
    } else {
        body = src.value("body").toString();
        summary = "Cloned from " + slug;
    }
    QString cloneId;
    QString cloneTitle = upTitle;
    QString cloneTags = normalizeTags(QStringLiteral("device clone %1").arg(src.value("category").toString()));
    if (upKind == QLatin1String("corpus")) {
        cloneId = QStringLiteral("clone-") + slug.left(38);
    } else if (upKind == QLatin1String("skill")) {
        const QString rest = slug.startsWith(QLatin1String("skill:")) ? slug.mid(6) : slug;
        const int slash = rest.indexOf(QLatin1Char('/'));
        const QString sk = (slash >= 0) ? rest.left(slash) : rest;
        const QString fn = (slash >= 0) ? rest.mid(slash + 1) : QStringLiteral("SKILL.md");
        const int fnSlash = fn.lastIndexOf(QLatin1Char('/'));
        const QString baseFn = (fnSlash >= 0) ? fn.mid(fnSlash + 1) : fn;
        const int dot = baseFn.lastIndexOf(QLatin1Char('.'));
        const QString stem = (dot > 0) ? baseFn.left(dot) : baseFn;
        cloneId = QStringLiteral("clone-") + slugify(sk + QLatin1Char('-') + stem).left(36);
        cloneTitle = QStringLiteral("Local copy: %1/%2").arg(sk, fn);
        cloneTags = normalizeTags(QStringLiteral("device clone %1").arg(slugify(sk)));
    } else {
        cloneId = QStringLiteral("clone-") + slugify(slug).left(36);
    }
    return QVariantMap{
        {"id", cloneId},
        {"kind", "device"},
        {"title", cloneTitle},
        {"summary", summary},
        {"body", body},
        {"tags", cloneTags},
        {"supersedes", ""},
        {"sourceSlug", slug},
        {"sourceType", sourceType},
        {"relation", "clone"},
    };
}

void Backend::setLocalKindFilter(const QString &kind) {
    if (m_localKindFilter == kind)
        return;
    m_localKindFilter = kind;
    emit localFilterChanged();
    reloadLocalList();
}

void Backend::setLocalSearch(const QString &query) {
    if (m_localSearch == query)
        return;
    m_localSearch = query;
    emit localFilterChanged();
    reloadLocalList();
}

void Backend::reloadLocalList() {
    m_localItems.clear();
    if (!m_localOpen) {
        emit localListChanged();
        loadSelectedLocalDetail();
        return;
    }

    QSqlDatabase loc = QSqlDatabase::database(m_locConnName);
    QSqlQuery q(loc);
    QStringList where;
    QVariantList binds;
    const bool archivedMode = (m_localKindFilter == "archived");
    const QString fts = archivedMode ? QString() : buildFtsExpr(m_localSearch, false);

    QString sql;
    if (!fts.isEmpty()) {
        sql = "SELECT e.id, e.kind, e.title, e.summary, e.source_slug, e.relation, e.updated_at, e.active, e.supersedes "
              "FROM local_fts f JOIN local_entries e ON e.id = f.entry_id "
              "WHERE local_fts MATCH ? ";
        binds << fts;
    } else {
        sql = "SELECT e.id, e.kind, e.title, e.summary, e.source_slug, e.relation, e.updated_at, e.active, e.supersedes "
              "FROM local_entries e ";
    }

    if (archivedMode) {
        where << "e.active = 0";
        const QString rawSearch = m_localSearch.trimmed();
        if (!rawSearch.isEmpty()) {
            static const QRegularExpression wsRe(QStringLiteral("\\s+"));
            const QStringList tokens = rawSearch.split(wsRe, Qt::SkipEmptyParts);
            for (const QString &tok : tokens) {
                const QString pat = '%' + escapeLike(tok) + '%';
                where << "(e.id LIKE ? ESCAPE '\\' OR e.title LIKE ? ESCAPE '\\' "
                         "OR COALESCE(e.summary, '') LIKE ? ESCAPE '\\' "
                         "OR COALESCE(e.tags, '') LIKE ? ESCAPE '\\' "
                         "OR COALESCE(e.supersedes, '') LIKE ? ESCAPE '\\' "
                         "OR e.body LIKE ? ESCAPE '\\')";
                for (int i = 0; i < 6; ++i)
                    binds << pat;
            }
        }
    } else {
        where << "e.active = 1";
        if (m_localKindFilter == "override" || m_localKindFilter == "device" || m_localKindFilter == "env" || m_localKindFilter == "logbook") {
            where << "e.kind = ?";
            binds << m_localKindFilter;
        }
    }

    if (!where.isEmpty())
        sql += (!fts.isEmpty() ? " AND " : " WHERE ") + where.join(" AND ");
    sql += " ORDER BY CASE e.kind WHEN 'override' THEN 0 WHEN 'device' THEN 1 WHEN 'env' THEN 2 ELSE 3 END, e.updated_at DESC, e.id ASC";

    q.prepare(sql);
    for (const QVariant &b : binds)
        q.addBindValue(b);

    if (q.exec()) {
        while (q.next()) {
            m_localItems << QVariantMap{
                {"id", q.value(0).toString()},
                {"kind", q.value(1).toString()},
                {"title", q.value(2).toString()},
                {"summary", q.value(3).toString()},
                {"sourceSlug", q.value(4).toString()},
                {"relation", q.value(5).toString()},
                {"updatedAt", q.value(6).toString()},
                {"active", q.value(7).toInt() != 0},
                {"supersedes", q.value(8).toString()},
            };
        }
    }

    bool stillPresent = false;
    for (const QVariant &v : m_localItems) {
        if (v.toMap().value("id").toString() == m_selectedLocalId) {
            stillPresent = true;
            break;
        }
    }
    if (!stillPresent)
        m_selectedLocalId = m_localItems.isEmpty() ? QString() : m_localItems.first().toMap().value("id").toString();

    emit localListChanged();
    loadSelectedLocalDetail();
}

void Backend::selectLocal(const QString &entryId) {
    if (m_selectedLocalId == entryId && !m_selectedLocal.isEmpty())
        return;
    m_selectedLocalId = entryId;
    loadSelectedLocalDetail();
}

void Backend::loadSelectedLocalDetail() {
    m_selectedLocal.clear();
    if (!m_localOpen || m_selectedLocalId.isEmpty()) {
        emit selectedLocalChanged();
        return;
    }
    QSqlDatabase loc = QSqlDatabase::database(m_locConnName);
    QSqlQuery q(loc);
    q.prepare("SELECT id, kind, title, summary, body, tags, supersedes, source_slug, relation, created_at, updated_at, active "
              "FROM local_entries WHERE id = ?");
    q.addBindValue(m_selectedLocalId);
    if (q.exec() && q.next()) {
        m_selectedLocal = QVariantMap{
            {"id", q.value(0).toString()},
            {"kind", q.value(1).toString()},
            {"title", q.value(2).toString()},
            {"summary", q.value(3).toString()},
            {"body", q.value(4).toString()},
            {"tags", q.value(5).toString()},
            {"supersedes", q.value(6).toString()},
            {"sourceSlug", q.value(7).toString()},
            {"relation", q.value(8).toString()},
            {"createdAt", q.value(9).toString()},
            {"updatedAt", q.value(10).toString()},
            {"active", q.value(11).toInt() != 0},
            {"revisionDigest", computeLocalEntryDigest(q)},
        };
    }
    emit selectedLocalChanged();
}

QString Backend::saveLocalEntry(const QString &id, const QString &kind, const QString &title,
                                const QString &summary, const QString &body, const QString &tags,
                                const QString &supersedes, const QString &sourceSlug,
                                const QString &relation, bool isNew, bool autoDedupeId,
                                const QString &sourceType) {
    return saveLocalEntryForPack(m_activePackId, m_activePack.upstreamDb, m_activePack.localDb,
                                 id, kind, title, summary, body, tags, supersedes, sourceSlug,
                                 relation, isNew, autoDedupeId, sourceType, {}, {}, {}, false);
}

QString Backend::saveLocalEntryForPack(const QString &packId, const QString &expectedUpstreamDb,
                                       const QString &expectedLocalDb,
                                       const QString &id, const QString &kind, const QString &title,
                                       const QString &summary, const QString &body, const QString &tags,
                                       const QString &supersedes, const QString &sourceSlug,
                                       const QString &relation, bool isNew, bool autoDedupeId,
                                       const QString &sourceType,
                                       const QString &expectedDbIdentity,
                                       const QString &expectedUpdatedAt,
                                       const QString &expectedDigest,
                                       bool requireRevisionTokens) {
    m_lastSavedLocalRevision.clear();
    m_lastCreatedLocalDbIdentity.clear();
    if (m_activePackId.isEmpty() || m_activePack.localDb.isEmpty()) {
        const QString err = QStringLiteral("No active pack configured; register a pack before saving local entries");
        setLastError(err);
        setNotice(err);
        return {};
    }
    if (!packId.isEmpty()
        && (packId != m_activePackId
            || (!expectedUpstreamDb.isEmpty() && expectedUpstreamDb != m_activePack.upstreamDb)
            || (!expectedLocalDb.isEmpty() && expectedLocalDb != m_activePack.localDb))) {
        const QString err = QStringLiteral("Editor target pack registration changed; reload before saving");
        setLastError(err);
        setNotice(err);
        return {};
    }
    if (!isNew && requireRevisionTokens
        && (expectedDbIdentity.trimmed().isEmpty()
            || expectedUpdatedAt.trimmed().isEmpty()
            || expectedDigest.trimmed().isEmpty())) {
        const QString err = QStringLiteral("Missing editor revision tokens; reload before saving");
        setLastError(err);
        setNotice(err);
        return {};
    }
    const QString cleanTitleRaw = title.trimmed();
    if (cleanTitleRaw.isEmpty() || body.trimmed().isEmpty()) {
        const QString err = QStringLiteral("Title and body are required");
        setLastError(err);
        setNotice(err);
        return {};
    }
    const QString cleanKind = (kind == "override" || kind == "device" || kind == "env" || kind == "logbook") ? kind : QStringLiteral("logbook");
    const QString cleanRelInput = (relation == "override" || relation == "clone" || relation == "note") ? relation : QStringLiteral("");
    if (isNew && (!sourceSlug.trimmed().isEmpty() || cleanRelInput == QStringLiteral("clone"))) {
        const QString reqSlug = sourceSlug.trimmed();
        const QString reqType = sourceType.trimmed().toLower();
        QString upReadyErr;
        bool sourceMissingOnly = false;
        if (!verifyActiveUpstreamReady(nullptr, &upReadyErr, reqSlug, &sourceMissingOnly, reqType)) {
            if (!sourceMissingOnly && m_upstreamHealthy) {
                m_upstreamHealthy = false;
                m_hasProblems = false;
                m_hasSkills = false;
                m_hasAssets = false;
                m_upstreamItems.clear();
                m_selectedUpstreamId.clear();
                m_selectedUpstream.clear();
                emit activePackChanged();
                emit upstreamListChanged();
                emit selectedUpstreamChanged();
                emit statusChanged();
            } else if (sourceMissingOnly) {
                reloadUpstreamList();
            }
            const QString err = upReadyErr.isEmpty()
                ? QStringLiteral("Refusing upstream-derived draft while active upstream database is unhealthy or mismatched")
                : upReadyErr;
            setLastError(err);
            setNotice(err);
            return {};
        }
        if (reqSlug.isEmpty()) {
            const QString err = QStringLiteral("Clone draft requires a non-empty upstream source slug");
            setLastError(err);
            setNotice(err);
            return {};
        }
    }

    QString baseId;
    bool dedupe = autoDedupeId;
    if (isNew) {
        const QString trimmedId = id.trimmed();
        if (!trimmedId.isEmpty() && !isValidExplicitLocalId(trimmedId)) {
            const QString err = QStringLiteral("Invalid local entry ID: %1").arg(trimmedId);
            setLastError(err);
            setNotice(err);
            return {};
        }
        baseId = trimmedId;
        if (baseId.isEmpty()) {
            dedupe = true;
            const QString titleSlug = slugify(cleanTitleRaw);
            const QString slugPart = titleSlug.isEmpty() ? QStringLiteral("entry") : titleSlug;
            if (cleanKind == "logbook") {
                const QString day = QDateTime::currentDateTimeUtc().toString("yyyy-MM-dd");
                baseId = QStringLiteral("log-%1-%2").arg(day, slugPart.left(32));
            } else {
                baseId = QStringLiteral("%1-%2").arg(cleanKind, slugPart.left(36));
            }
        }
    } else {
        if (id.isEmpty()) {
            const QString err = QStringLiteral("Cannot update local entry with empty ID");
            setLastError(err);
            setNotice(err);
            return {};
        }
        // F2: preserve existing ID byte-for-byte on edit (do not trim).
        baseId = id;
    }

    QString identErr;
    if (!verifyExpectedLocalDbIdentityBeforeOpen(expectedDbIdentity, QStringLiteral("saving"), &identErr)) {
        setLastError(identErr);
        setNotice(identErr);
        return {};
    }

    const bool expectNewDb = (expectedDbIdentity == QLatin1String("__ABSENT__"));
    if (!ensureLocalSchema(expectNewDb, expectedDbIdentity) || !m_localOpen)
        return {};
    if (expectNewDb)
        m_lastCreatedLocalDbIdentity = activeLocalDbIdentity();

    if (t_beforeLocalSaveLockHook) {
        auto hook = std::move(t_beforeLocalSaveLockHook);
        t_beforeLocalSaveLockHook = nullptr;
        hook();
    }

    QString lockErr;
    AdvisoryFileLock regLock;
    if (!regLock.lockForRegistry(m_registryPath, &lockErr)) {
        setLastError(lockErr);
        setNotice(lockErr);
        return {};
    }
    if (!verifyLiveCrossPackOwnershipLocked(m_activePack.id, m_activePack.upstreamDb, m_activePack.localDb, &lockErr)) {
        setLastError(lockErr);
        setNotice(lockErr);
        return {};
    }
    AdvisoryFileLock fileLock;
    if (!fileLock.lockForLocalDb(m_activePack.localDb, &lockErr)) {
        setLastError(lockErr);
        setNotice(lockErr);
        return {};
    }
    const uint sidecarMask = snapshotSidecarMask(m_activePack.localDb);

    QSqlDatabase loc = QSqlDatabase::database(m_locConnName);
    const QString now = utcNow();
    bool summaryIsNull = false;
    bool tagsIsNull = false;
    bool supIsNull = false;
    QString cleanTitle = isNew ? cleanTitleRaw : title;
    const QString cleanBody = body;
    QString cleanSummary = (isNew && summary.isEmpty()) ? firstNonEmptyLine(body, 140) : nonNull(summary);
    QString cleanTags = isNew ? normalizeTags(tags.trimmed().isEmpty() ? cleanKind : tags) : nonNull(tags);
    QString cleanSup = nonNull(supersedes.trimmed());
    QString cleanSrc = nonNull(sourceSlug.trimmed());
    QString cleanRel = cleanRelInput;

    QSqlQuery tx(loc);
    if (!tx.exec("BEGIN IMMEDIATE")) {
        const QString err = QStringLiteral("Failed to begin local save transaction: %1").arg(tx.lastError().text());
        setLastError(err);
        setNotice(err);
        return {};
    }

    bool committed = false;
    auto rollbackOnFail = qScopeGuard([&] {
        if (!committed)
            QSqlQuery(loc).exec("ROLLBACK");
    });

    QString cleanId = baseId;
    QString createdAt = now;
    int activeVal = 1;

    // F99 + F114: Verify live database identity inside BEGIN IMMEDIATE before inserting OR updating.
    if (expectedDbIdentity == QLatin1String("__ABSENT__")) {
        struct stat curSt {};
        if (::lstat(QFile::encodeName(m_activePack.localDb).constData(), &curSt) != 0
            || QStringLiteral("%1:%2").arg(curSt.st_dev).arg(curSt.st_ino) != activeLocalDbIdentity()) {
            const QString err = QStringLiteral("Local database was replaced while editor was open; reload before saving");
            setLastError(err);
            setNotice(err);
            return {};
        }
    } else if (!expectedDbIdentity.isEmpty()) {
        struct stat curSt {};
        if (::lstat(QFile::encodeName(m_activePack.localDb).constData(), &curSt) != 0
            || QStringLiteral("%1:%2").arg(curSt.st_dev).arg(curSt.st_ino) != activeLocalDbIdentity()
            || activeLocalDbIdentity() != expectedDbIdentity) {
            const QString err = QStringLiteral("Local database was replaced while editor was open; reload before saving");
            setLastError(err);
            setNotice(err);
            return {};
        }
    }

    if (isNew) {
        if (dedupe) {
            QString cand = baseId;
            int n = 2;
            while (true) {
                QSqlQuery chk(loc);
                chk.prepare("SELECT 1 FROM local_entries WHERE id = ? LIMIT 1");
                chk.addBindValue(cand);
                if (!chk.exec()) {
                    const QString err = QStringLiteral("Failed checking ID availability: %1").arg(chk.lastError().text());
                    setLastError(err);
                    setNotice(err);
                    return {};
                }
                if (!chk.next())
                    break;
                cand = QStringLiteral("%1-%2").arg(baseId).arg(n++);
            }
            cleanId = cand;
        } else {
            QSqlQuery chk(loc);
            chk.prepare("SELECT 1 FROM local_entries WHERE id = ? LIMIT 1");
            chk.addBindValue(cleanId);
            if (!chk.exec()) {
                const QString err = QStringLiteral("Failed checking duplicate ID: %1").arg(chk.lastError().text());
                setLastError(err);
                setNotice(err);
                return {};
            }
            if (chk.next()) {
                const QString err = QStringLiteral("Entry local:%1 already exists").arg(cleanId);
                setLastError(err);
                setNotice(err);
                return {};
            }
        }
    } else {
        QSqlQuery chkRaw(loc);
        chkRaw.prepare(
            "SELECT typeof(id), typeof(kind), typeof(title), typeof(summary), typeof(body), "
            "typeof(tags), typeof(supersedes), typeof(source_slug), typeof(relation), "
            "typeof(created_at), typeof(updated_at), typeof(active), "
            "CAST(id AS BLOB), CAST(kind AS BLOB), CAST(title AS BLOB), CAST(summary AS BLOB), "
            "CAST(body AS BLOB), CAST(tags AS BLOB), CAST(supersedes AS BLOB), "
            "CAST(source_slug AS BLOB), CAST(relation AS BLOB), "
            "CAST(created_at AS BLOB), CAST(updated_at AS BLOB), active, kind "
            "FROM local_entries WHERE id = ?");
        chkRaw.addBindValue(cleanId);
        if (!chkRaw.exec()) {
            const QString err = QStringLiteral("Failed validating existing entry: %1").arg(chkRaw.lastError().text());
            setLastError(err);
            setNotice(err);
            return {};
        }
        if (!chkRaw.next()) {
            const QString err = QStringLiteral("Entry local:%1 no longer exists").arg(cleanId);
            setLastError(err);
            setNotice(err);
            return {};
        }
        auto isTextOrNull = [&](int idx, bool allowNull) -> bool {
            const QString t = chkRaw.value(idx).toString();
            return t == QLatin1String("text") || (allowNull && t == QLatin1String("null"));
        };
        const qint64 rawAct = chkRaw.value(23).toLongLong();
        const QString rawKind = chkRaw.value(24).toString();
        bool rowValid = isTextOrNull(0, false) && isTextOrNull(1, false) && isTextOrNull(2, false)
            && isTextOrNull(3, true) && isTextOrNull(4, false) && isTextOrNull(5, true)
            && isTextOrNull(6, true) && isTextOrNull(7, false) && isTextOrNull(8, false)
            && isTextOrNull(9, false) && isTextOrNull(10, false)
            && chkRaw.value(11).toString() == QLatin1String("integer")
            && (rawAct == 0 || rawAct == 1)
            && (rawKind == QLatin1String("override") || rawKind == QLatin1String("device")
                || rawKind == QLatin1String("env") || rawKind == QLatin1String("logbook"));
        for (int ci = 12; rowValid && ci <= 22; ++ci) {
            if (!chkRaw.isNull(ci) && !isValidUtf8Bytes(chkRaw.value(ci).toByteArray()))
                rowValid = false;
        }
        if (!rowValid) {
            const QString err = QStringLiteral("Existing local:%1 contains invalid UTF-8 text or column type; refusing overwrite").arg(cleanId);
            setLastError(err);
            setNotice(err);
            return {};
        }

        QSqlQuery sel(loc);
        sel.prepare("SELECT id, kind, title, summary, body, tags, supersedes, source_slug, relation, created_at, updated_at, active "
                    "FROM local_entries WHERE id = ?");
        sel.addBindValue(cleanId);
        if (!sel.exec()) {
            const QString err = QStringLiteral("Failed reading existing entry: %1").arg(sel.lastError().text());
            setLastError(err);
            setNotice(err);
            return {};
        }
        if (!sel.next()) {
            const QString err = QStringLiteral("Entry local:%1 no longer exists").arg(cleanId);
            setLastError(err);
            setNotice(err);
            return {};
        }
        if (!expectedDigest.isEmpty() && computeLocalEntryDigest(sel) != expectedDigest) {
            const QString err = QStringLiteral("Entry local:%1 changed since editor opened; reload before saving").arg(cleanId);
            setLastError(err);
            setNotice(err);
            return {};
        }
        if (!expectedUpdatedAt.isEmpty() && sel.value(10).toString() != expectedUpdatedAt) {
            const QString err = QStringLiteral("Entry local:%1 changed since editor opened; reload before saving").arg(cleanId);
            setLastError(err);
            setNotice(err);
            return {};
        }
        createdAt = sel.value(9).toString();
        if (createdAt.isEmpty())
            createdAt = now;
        activeVal = (sel.value(11).toInt() != 0) ? 1 : 0;

        // Core F27 + UI F43: preserve unchanged stored fields and SQL NULLs verbatim on edit.
        const QString origTitle = sel.value(2).toString();
        const bool origSummaryWasNull = sel.value(3).isNull();
        const QString origSummary = origSummaryWasNull ? QString() : sel.value(3).toString();
        const bool origTagsWasNull = sel.value(5).isNull();
        const QString origTags = origTagsWasNull ? QString() : sel.value(5).toString();
        const bool origSupWasNull = sel.value(6).isNull();
        const QString origSup = origSupWasNull ? QString() : sel.value(6).toString();
        const QString origSrc = sel.value(7).toString();
        const QString origRel = sel.value(8).toString();

        cleanTitle = (title == origTitle) ? origTitle : cleanTitleRaw;
        if (origSummaryWasNull && summary.isEmpty()) {
            summaryIsNull = true;
            cleanSummary.clear();
        } else {
            cleanSummary = (nonNull(summary) == origSummary) ? origSummary : nonNull(summary);
        }
        if (origTagsWasNull && tags.isEmpty()) {
            tagsIsNull = true;
            cleanTags.clear();
        } else if (nonNull(tags) == origTags) {
            cleanTags = origTags;
        } else if (tags.trimmed().isEmpty()) {
            cleanTags = QStringLiteral("");
        } else {
            cleanTags = normalizeTags(tags);
        }
        if (origSupWasNull && supersedes.isEmpty()) {
            supIsNull = true;
            cleanSup.clear();
        } else {
            cleanSup = (nonNull(supersedes) == origSup) ? origSup : nonNull(supersedes.trimmed());
        }
        cleanSrc = (nonNull(sourceSlug) == origSrc) ? origSrc : nonNull(sourceSlug.trimmed());
        cleanRel = (nonNull(relation) == origRel && (origRel.isEmpty() || origRel == "override" || origRel == "clone" || origRel == "note"))
            ? origRel
            : cleanRelInput;

        // UI F84: Validate changed non-empty sourceSlug on existing-entry edits.
        if (!cleanSrc.isEmpty() && cleanSrc != origSrc) {
            const QString reqType = sourceType.trimmed().toLower();
            QString upReadyErr;
            bool sourceMissingOnly = false;
            if (!verifyActiveUpstreamReady(nullptr, &upReadyErr, cleanSrc, &sourceMissingOnly, reqType)) {
                QSqlQuery(loc).exec("ROLLBACK");
                committed = true;
                if (!sourceMissingOnly && m_upstreamHealthy) {
                    m_upstreamHealthy = false;
                    m_hasProblems = false;
                    m_hasSkills = false;
                    m_hasAssets = false;
                    m_upstreamItems.clear();
                    m_selectedUpstreamId.clear();
                    m_selectedUpstream.clear();
                    emit activePackChanged();
                    emit upstreamListChanged();
                    emit selectedUpstreamChanged();
                    emit statusChanged();
                } else if (sourceMissingOnly) {
                    reloadUpstreamList();
                }
                const QString err = upReadyErr.isEmpty()
                    ? QStringLiteral("Refusing source link update while active upstream database is unhealthy or mismatched")
                    : upReadyErr;
                setLastError(err);
                setNotice(err);
                return {};
            }
        }

        QSqlQuery delFts(loc);
        delFts.prepare("DELETE FROM local_fts WHERE entry_id = ?");
        delFts.addBindValue(cleanId);
        if (!delFts.exec()) {
            const QString err = QStringLiteral("Failed updating FTS index: %1").arg(delFts.lastError().text());
            setLastError(err);
            setNotice(err);
            return {};
        }

        QSqlQuery delEntry(loc);
        delEntry.prepare("DELETE FROM local_entries WHERE id = ?");
        delEntry.addBindValue(cleanId);
        if (!delEntry.exec()) {
            const QString err = QStringLiteral("Failed updating local entry: %1").arg(delEntry.lastError().text());
            setLastError(err);
            setNotice(err);
            return {};
        }
    }

    const QVariant summaryBind = summaryIsNull ? QVariant(QMetaType::fromType<QString>()) : QVariant(cleanSummary);
    const QVariant tagsBind = tagsIsNull ? QVariant(QMetaType::fromType<QString>()) : QVariant(cleanTags);
    const QVariant supBind = supIsNull ? QVariant(QMetaType::fromType<QString>()) : QVariant(cleanSup);

    QSqlQuery ins(loc);
    ins.prepare(
        "INSERT INTO local_entries(id, kind, title, summary, body, tags, supersedes, source_slug, relation, created_at, updated_at, active) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)");
    ins.addBindValue(cleanId);
    ins.addBindValue(cleanKind);
    ins.addBindValue(cleanTitle);
    ins.addBindValue(summaryBind);
    ins.addBindValue(cleanBody);
    ins.addBindValue(tagsBind);
    ins.addBindValue(supBind);
    ins.addBindValue(cleanSrc);
    ins.addBindValue(cleanRel);
    ins.addBindValue(createdAt);
    ins.addBindValue(now);
    ins.addBindValue(activeVal);
    if (!ins.exec()) {
        const QString err = QStringLiteral("Failed saving local:%1: %2").arg(cleanId, ins.lastError().text());
        setLastError(err);
        setNotice(err);
        return {};
    }

    const qint64 rowId = ins.lastInsertId().toLongLong();
    if (rowId <= 0) {
        const QString err = QStringLiteral("Failed obtaining rowid for local:%1").arg(cleanId);
        setLastError(err);
        setNotice(err);
        return {};
    }

    if (activeVal != 0) {
        QSqlQuery insFts(loc);
        insFts.prepare("INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) VALUES (?, ?, ?, ?, ?, ?, ?)");
        insFts.addBindValue(rowId);
        insFts.addBindValue(cleanTitle);
        insFts.addBindValue(cleanSummary);
        insFts.addBindValue(cleanSup);
        insFts.addBindValue(cleanTags);
        insFts.addBindValue(cleanBody);
        insFts.addBindValue(cleanId);
        if (!insFts.exec()) {
            const QString err = QStringLiteral("Failed indexing local:%1: %2").arg(cleanId, insFts.lastError().text());
            setLastError(err);
            setNotice(err);
            return {};
        }
    }

    if (isNew) {
        QString autoErr;
        if (!updateAutoAllocatedIdMarkerTx(loc, cleanId, dedupe, &autoErr)) {
            setLastError(autoErr);
            setNotice(autoErr);
            return {};
        }
    }

    QVariantMap pendingSavedRevision;
    {
        QSqlQuery revQ(loc);
        revQ.prepare("SELECT id, kind, title, summary, body, tags, supersedes, source_slug, relation, created_at, updated_at, active "
                     "FROM local_entries WHERE id = ?");
        revQ.addBindValue(cleanId);
        if (!revQ.exec() || !revQ.next()) {
            const QString err = QStringLiteral("Failed reading saved revision for local:%1").arg(cleanId);
            setLastError(err);
            setNotice(err);
            return {};
        }
        pendingSavedRevision = QVariantMap{
            {"id", cleanId},
            {"kind", revQ.value(1).toString()},
            {"title", revQ.value(2).toString()},
            {"summary", revQ.value(3).isNull() ? QString() : revQ.value(3).toString()},
            {"body", revQ.value(4).toString()},
            {"tags", revQ.value(5).isNull() ? QString() : revQ.value(5).toString()},
            {"supersedes", revQ.value(6).isNull() ? QString() : revQ.value(6).toString()},
            {"sourceSlug", revQ.value(7).toString()},
            {"relation", revQ.value(8).toString()},
            {"dbIdentity", activeLocalDbIdentity()},
            {"updatedAt", revQ.value(10).toString()},
            {"revisionDigest", computeLocalEntryDigest(revQ)},
            {"active", revQ.value(11).toInt() != 0},
        };
    }

    if (!tx.exec("COMMIT")) {
        const QString err = QStringLiteral("Failed committing local:%1: %2").arg(cleanId, tx.lastError().text());
        setLastError(err);
        setNotice(err);
        return {};
    }
    committed = true;
    QString permErr;
    const bool permOk = tightenNewSidecarPermissions(m_activePack.localDb, sidecarMask, &permErr);
    fileLock.unlock();
    regLock.unlock();
    m_lastSavedLocalRevision = pendingSavedRevision;
    m_selectedLocalId = cleanId;
    if (activeVal != 0 && m_localKindFilter == "archived") {
        m_localKindFilter = QStringLiteral("all");
        emit localFilterChanged();
    }
    reloadLocalList();
    reloadUpstreamList();
    computeStatus(m_cachedUpdateByPack.value(m_activePackId));
    if (!permOk) {
        const QString combined = QStringLiteral("Saved local:%1, but %2").arg(cleanId, permErr);
        setLastError(combined);
        setNotice(combined);
        return cleanId;
    }

    setLastError({});
    setNotice(QStringLiteral("Saved local:%1").arg(cleanId));
    return cleanId;
}

bool Backend::setLocalActive(const QString &entryId, bool active) {
    return setLocalActiveImpl({}, {}, {}, {}, entryId, active, {}, {}, false);
}

bool Backend::setLocalActiveForPack(const QString &packId, const QString &expectedUpstreamDb,
                                    const QString &expectedLocalDb, const QString &expectedDbIdentity,
                                    const QString &entryId, bool active,
                                    const QString &expectedUpdatedAt, const QString &expectedDigest) {
    return setLocalActiveImpl(packId, expectedUpstreamDb, expectedLocalDb, expectedDbIdentity,
                              entryId, active, expectedUpdatedAt, expectedDigest, true);
}

bool Backend::setLocalActiveImpl(const QString &packId, const QString &expectedUpstreamDb,
                                 const QString &expectedLocalDb, const QString &expectedDbIdentity,
                                 const QString &entryId, bool active,
                                 const QString &expectedUpdatedAt, const QString &expectedDigest,
                                 bool requireConfirmedIdentity) {
    if (!packId.isEmpty()
        && (packId != m_activePackId
            || (!expectedUpstreamDb.isEmpty() && expectedUpstreamDb != m_activePack.upstreamDb)
            || (!expectedLocalDb.isEmpty() && expectedLocalDb != m_activePack.localDb))) {
        const QString err = QStringLiteral("Pack registration changed before changing entry state; reload first");
        setLastError(err);
        setNotice(err);
        return false;
    }
    if (requireConfirmedIdentity && expectedDbIdentity.trimmed().isEmpty()) {
        const QString err = QStringLiteral("Missing confirmed database identity for state change");
        setLastError(err);
        setNotice(err);
        return false;
    }
    QString identErr;
    if (!verifyExpectedLocalDbIdentityBeforeOpen(expectedDbIdentity, QStringLiteral("changing entry state"), &identErr)) {
        setLastError(identErr);
        setNotice(identErr);
        return false;
    }
    if (!ensureLocalSchema(false, expectedDbIdentity) || !m_localOpen || entryId.isEmpty())
        return false;
    if (!expectedDbIdentity.isEmpty() && activeLocalDbIdentity() != expectedDbIdentity) {
        const QString err = QStringLiteral("Local database identity changed; reload before changing entry state");
        setLastError(err);
        setNotice(err);
        return false;
    }

    QString lockErr;
    AdvisoryFileLock regLock;
    if (!regLock.lockForRegistry(m_registryPath, &lockErr)) {
        setLastError(lockErr);
        setNotice(lockErr);
        return false;
    }
    if (!verifyLiveCrossPackOwnershipLocked(m_activePack.id, m_activePack.upstreamDb, m_activePack.localDb, &lockErr)) {
        setLastError(lockErr);
        setNotice(lockErr);
        return false;
    }
    AdvisoryFileLock fileLock;
    if (!fileLock.lockForLocalDb(m_activePack.localDb, &lockErr)) {
        setLastError(lockErr);
        setNotice(lockErr);
        return false;
    }
    const uint sidecarMask = snapshotSidecarMask(m_activePack.localDb);

    QSqlDatabase loc = QSqlDatabase::database(m_locConnName);
    QSqlQuery tx(loc);
    if (!tx.exec("BEGIN IMMEDIATE")) {
        setLastError(QStringLiteral("Failed starting transaction: %1").arg(tx.lastError().text()));
        return false;
    }

    bool committed = false;
    auto rollbackOnFail = qScopeGuard([&] {
        if (!committed)
            QSqlQuery(loc).exec("ROLLBACK");
    });

    struct stat curSt {};
    if (::lstat(m_activePack.localDb.toLocal8Bit().constData(), &curSt) != 0
        || QStringLiteral("%1:%2").arg(curSt.st_dev).arg(curSt.st_ino) != activeLocalDbIdentity()
        || (!expectedDbIdentity.isEmpty() && activeLocalDbIdentity() != expectedDbIdentity)) {
        const QString err = QStringLiteral("Local database was replaced; reload before changing entry state");
        setLastError(err);
        setNotice(err);
        return false;
    }

    QSqlQuery chk(loc);
    chk.prepare("SELECT id, kind, title, summary, body, tags, supersedes, source_slug, relation, created_at, updated_at, active, rowid "
                "FROM local_entries WHERE id = ?");
    chk.addBindValue(entryId);
    if (!chk.exec() || !chk.next()) {
        const QString err = QStringLiteral("Entry local:%1 not found").arg(entryId);
        setLastError(err);
        setNotice(err);
        return false;
    }
    if (!expectedDigest.isEmpty() && computeLocalEntryDigest(chk) != expectedDigest) {
        const QString err = QStringLiteral("Entry local:%1 changed externally; reload before changing state").arg(entryId);
        setLastError(err);
        setNotice(err);
        return false;
    }
    if (!expectedUpdatedAt.isEmpty() && chk.value(10).toString() != expectedUpdatedAt) {
        const QString err = QStringLiteral("Entry local:%1 changed externally; reload before changing state").arg(entryId);
        setLastError(err);
        setNotice(err);
        return false;
    }

    const qint64 rowId = chk.value(12).toLongLong();
    const QString ftsTitle = chk.value(2).toString();
    const QString ftsSummary = chk.value(3).isNull() ? QString() : chk.value(3).toString();
    const QString ftsSupersedes = chk.value(6).isNull() ? QString() : chk.value(6).toString();
    const QString ftsTags = chk.value(5).isNull() ? QString() : chk.value(5).toString();
    const QString ftsBody = chk.value(4).toString();
    QSqlQuery upd(loc);
    upd.prepare("UPDATE local_entries SET active = ?, updated_at = ? WHERE id = ?");
    upd.addBindValue(active ? 1 : 0);
    upd.addBindValue(utcNow());
    upd.addBindValue(entryId);
    if (!upd.exec()) {
        const QString err = QStringLiteral("Failed updating local:%1: %2").arg(entryId, upd.lastError().text());
        setLastError(err);
        setNotice(err);
        return false;
    }

    QSqlQuery delFts(loc);
    delFts.prepare("DELETE FROM local_fts WHERE entry_id = ?");
    delFts.addBindValue(entryId);
    if (!delFts.exec()) {
        const QString err = QStringLiteral("Failed removing FTS for local:%1: %2").arg(entryId, delFts.lastError().text());
        setLastError(err);
        setNotice(err);
        return false;
    }
    if (active) {
        QSqlQuery insFts(loc);
        insFts.prepare("INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) VALUES (?, ?, ?, ?, ?, ?, ?)");
        insFts.addBindValue(rowId);
        insFts.addBindValue(ftsTitle);
        insFts.addBindValue(ftsSummary);
        insFts.addBindValue(ftsSupersedes);
        insFts.addBindValue(ftsTags);
        insFts.addBindValue(ftsBody);
        insFts.addBindValue(entryId);
        if (!insFts.exec()) {
            const QString err = QStringLiteral("Failed restoring FTS for local:%1: %2").arg(entryId, insFts.lastError().text());
            setLastError(err);
            setNotice(err);
            return false;
        }
    }

    if (!tx.exec("COMMIT")) {
        const QString err = QStringLiteral("Failed committing state change: %1").arg(tx.lastError().text());
        setLastError(err);
        setNotice(err);
        return false;
    }
    committed = true;
    QString permErr;
    const bool permOk = tightenNewSidecarPermissions(m_activePack.localDb, sidecarMask, &permErr);
    fileLock.unlock();
    regLock.unlock();
    reloadLocalList();
    reloadUpstreamList();
    computeStatus(m_cachedUpdateByPack.value(m_activePackId));
    if (!permOk) {
        const QString combined = QStringLiteral("%1 local:%2, but %3")
                                     .arg(active ? QStringLiteral("Restored") : QStringLiteral("Archived"), entryId, permErr);
        setLastError(combined);
        setNotice(combined);
        return false;
    }

    setLastError({});
    setNotice(active ? QStringLiteral("Restored local:%1").arg(entryId)
                     : QStringLiteral("Archived local:%1").arg(entryId));
    return true;
}

bool Backend::deleteLocalEntry(const QString &entryId) {
    return deleteLocalEntryImpl({}, {}, {}, {}, {}, {}, entryId, false);
}

bool Backend::deleteLocalEntryForPack(const QString &packId, const QString &expectedUpstreamDb,
                                      const QString &expectedLocalDb, const QString &entryId) {
    return deleteLocalEntryImpl(packId, expectedUpstreamDb, expectedLocalDb, {}, {}, {}, entryId, false);
}

bool Backend::deleteLocalEntryForPackVerified(const QString &packId, const QString &expectedUpstreamDb,
                                              const QString &expectedLocalDb, const QString &expectedDbIdentity,
                                              const QString &expectedUpdatedAt, const QString &expectedDigest,
                                              const QString &entryId) {
    return deleteLocalEntryImpl(packId, expectedUpstreamDb, expectedLocalDb,
                                expectedDbIdentity, expectedUpdatedAt, expectedDigest, entryId, true);
}

bool Backend::deleteLocalEntryImpl(const QString &packId, const QString &expectedUpstreamDb,
                                   const QString &expectedLocalDb, const QString &expectedDbIdentity,
                                   const QString &expectedUpdatedAt, const QString &expectedDigest,
                                   const QString &entryId, bool requireConfirmedIdentity) {
    m_lastDeleteCommitted = false;
    if (!packId.isEmpty()
        && (packId != m_activePackId
            || (!expectedUpstreamDb.isEmpty() && expectedUpstreamDb != m_activePack.upstreamDb)
            || (!expectedLocalDb.isEmpty() && expectedLocalDb != m_activePack.localDb))) {
        const QString err = QStringLiteral("Pack registration changed while delete confirmation was open; reload before deleting");
        setLastError(err);
        setNotice(err);
        return false;
    }
    if (requireConfirmedIdentity && (expectedDbIdentity.trimmed().isEmpty() || expectedDigest.trimmed().isEmpty())) {
        const QString err = QStringLiteral("Missing confirmed database identity or entry revision digest for deletion");
        setLastError(err);
        setNotice(err);
        return false;
    }
    QString identErr;
    if (!verifyExpectedLocalDbIdentityBeforeOpen(expectedDbIdentity, QStringLiteral("deleting"), &identErr)) {
        setLastError(identErr);
        setNotice(identErr);
        return false;
    }
    if (!ensureLocalSchema(false, expectedDbIdentity) || !m_localOpen || entryId.isEmpty())
        return false;
    if (!expectedDbIdentity.isEmpty() && activeLocalDbIdentity() != expectedDbIdentity) {
        const QString err = QStringLiteral("Local database identity changed while delete confirmation was open; reload before deleting");
        setLastError(err);
        setNotice(err);
        return false;
    }

    QString lockErr;
    AdvisoryFileLock regLock;
    if (!regLock.lockForRegistry(m_registryPath, &lockErr)) {
        setLastError(lockErr);
        setNotice(lockErr);
        return false;
    }
    if (!verifyLiveCrossPackOwnershipLocked(m_activePack.id, m_activePack.upstreamDb, m_activePack.localDb, &lockErr)) {
        setLastError(lockErr);
        setNotice(lockErr);
        return false;
    }
    AdvisoryFileLock fileLock;
    if (!fileLock.lockForLocalDb(m_activePack.localDb, &lockErr)) {
        setLastError(lockErr);
        setNotice(lockErr);
        return false;
    }
    const uint sidecarMask = snapshotSidecarMask(m_activePack.localDb);

    QSqlDatabase loc = QSqlDatabase::database(m_locConnName);
    QSqlQuery tx(loc);
    if (!tx.exec("BEGIN IMMEDIATE")) {
        const QString err = QStringLiteral("Failed starting delete transaction: %1").arg(tx.lastError().text());
        setLastError(err);
        setNotice(err);
        return false;
    }

    bool committed = false;
    auto rollbackOnFail = qScopeGuard([&] {
        if (!committed)
            QSqlQuery(loc).exec("ROLLBACK");
    });

    // UI F35 + F47: Verify both live database identity and full entry digest inside the transaction before deleting.
    struct stat curSt {};
    if (::lstat(m_activePack.localDb.toLocal8Bit().constData(), &curSt) != 0
        || QStringLiteral("%1:%2").arg(curSt.st_dev).arg(curSt.st_ino) != activeLocalDbIdentity()
        || (!expectedDbIdentity.isEmpty() && activeLocalDbIdentity() != expectedDbIdentity)) {
        const QString err = QStringLiteral("Local database was replaced while delete confirmation was open; reload before deleting");
        setLastError(err);
        setNotice(err);
        return false;
    }
    QSqlQuery chk(loc);
    chk.prepare("SELECT id, kind, title, summary, body, tags, supersedes, source_slug, relation, created_at, updated_at, active "
                "FROM local_entries WHERE id = ?");
    chk.addBindValue(entryId);
    if (!chk.exec() || !chk.next()) {
        const QString err = QStringLiteral("Entry local:%1 no longer exists").arg(entryId);
        setLastError(err);
        setNotice(err);
        return false;
    }
    if (!expectedDigest.isEmpty() && computeLocalEntryDigest(chk) != expectedDigest) {
        const QString err = QStringLiteral("Entry local:%1 changed since delete confirmation opened; reload before deleting").arg(entryId);
        setLastError(err);
        setNotice(err);
        return false;
    }
    if (!expectedUpdatedAt.isEmpty() && chk.value(10).toString() != expectedUpdatedAt) {
        const QString err = QStringLiteral("Entry local:%1 changed since delete confirmation opened; reload before deleting").arg(entryId);
        setLastError(err);
        setNotice(err);
        return false;
    }

    QSqlQuery del(loc);
    del.prepare("DELETE FROM local_entries WHERE id = ?");
    del.addBindValue(entryId);
    if (!del.exec() || del.numRowsAffected() <= 0) {
        const QString err = QStringLiteral("Failed deleting local:%1").arg(entryId);
        setLastError(err);
        setNotice(err);
        return false;
    }
    QSqlQuery delFts(loc);
    delFts.prepare("DELETE FROM local_fts WHERE entry_id = ?");
    delFts.addBindValue(entryId);
    if (!delFts.exec()) {
        const QString err = QStringLiteral("Failed deleting FTS for local:%1: %2").arg(entryId, delFts.lastError().text());
        setLastError(err);
        setNotice(err);
        return false;
    }
    QString autoErr;
    if (!updateAutoAllocatedIdMarkerTx(loc, entryId, false, &autoErr)) {
        setLastError(autoErr);
        setNotice(autoErr);
        return false;
    }
    if (!tx.exec("COMMIT")) {
        const QString err = QStringLiteral("Failed committing delete: %1").arg(tx.lastError().text());
        setLastError(err);
        setNotice(err);
        return false;
    }
    committed = true;
    m_lastDeleteCommitted = true;
    QString permErr;
    const bool permOk = tightenNewSidecarPermissions(m_activePack.localDb, sidecarMask, &permErr);
    fileLock.unlock();
    regLock.unlock();
    if (m_selectedLocalId == entryId)
        m_selectedLocalId.clear();
    reloadLocalList();
    reloadUpstreamList();
    computeStatus(m_cachedUpdateByPack.value(m_activePackId));
    if (!permOk) {
        const QString combined = QStringLiteral("Deleted local:%1, but %2").arg(entryId, permErr);
        setLastError(combined);
        setNotice(combined);
        return false;
    }

    setLastError({});
    setNotice(QStringLiteral("Deleted local:%1").arg(entryId));
    return true;
}

QString Backend::computeFileSha256(const QString &path) const {
    QFile f(path);
    if (!f.open(QIODevice::ReadOnly))
        return {};
    QCryptographicHash hash(QCryptographicHash::Sha256);
    if (!hash.addData(&f))
        return {};
    return QString::fromLatin1(hash.result().toHex());
}

bool Backend::quickCheckDb(const QString &path) const {
    if (!QFileInfo::exists(path))
        return false;
    const QString tmpName = QStringLiteral("opinionated_chk_%1").arg(g_connSeq.fetch_add(1));
    bool ok = false;
    {
        QSqlDatabase db = QSqlDatabase::addDatabase("QSQLITE", tmpName);
        db.setDatabaseName(path);
        db.setConnectOptions("QSQLITE_OPEN_READONLY");
        if (db.open()) {
            QSqlQuery q(db);
            if (q.exec("PRAGMA quick_check") && q.next())
                ok = (q.value(0).toString() == "ok");
            db.close();
        }
    }
    QSqlDatabase::removeDatabase(tmpName);
    return ok;
}

QHash<QString, QString> Backend::readActiveUpstreamMeta() const {
    QHash<QString, QString> meta;
    if (!m_upstreamOpen)
        return meta;
    QSqlDatabase up = QSqlDatabase::database(m_upConnName);
    readMetaTableTextOnly(up, &meta);
    return meta;
}

void Backend::syncUpstreamFiltersAndNotify(bool prevHasProblems, bool prevHasSkills, bool prevHasAssets,
                                           const QVariantList &prevCategories, bool forceNotify) {
    const QVariantList prevSkillSources = m_upstreamSkillSources;
    const QVariantList prevSkillTiers = m_upstreamSkillTiers;
    loadUpstreamCategories();
    loadUpstreamSkillSources();
    loadUpstreamSkillTiers();
    bool filterChanged = false;
    auto sectionAvailable = [&](const QString &sec) {
        if (sec == QLatin1String("corpus"))
            return m_hasProblems;
        if (sec == QLatin1String("skills"))
            return m_hasSkills;
        if (sec == QLatin1String("assets"))
            return m_hasAssets;
        return false;
    };
    if (!sectionAvailable(m_upstreamSection)) {
        const QString nextSec = preferredUpstreamSection();
        if (nextSec != m_upstreamSection) {
            m_upstreamSection = nextSec;
            filterChanged = true;
        }
    }
    if (!m_upstreamCategory.isEmpty()) {
        bool catValid = false;
        for (const QVariant &cv : m_upstreamCategories) {
            if (cv.toMap().value(QStringLiteral("key")).toString() == m_upstreamCategory) {
                catValid = true;
                break;
            }
        }
        if (!catValid) {
            m_upstreamCategory.clear();
            filterChanged = true;
        }
    }
    if (!m_upstreamSkillSource.isEmpty()) {
        bool srcValid = false;
        for (const QVariant &sv : m_upstreamSkillSources) {
            if (sv.toMap().value(QStringLiteral("key")).toString() == m_upstreamSkillSource) {
                srcValid = true;
                break;
            }
        }
        if (!srcValid) {
            m_upstreamSkillSource.clear();
            filterChanged = true;
        }
    }
    if (!m_upstreamSkillTier.isEmpty()) {
        bool tierValid = false;
        for (const QVariant &tv : m_upstreamSkillTiers) {
            if (tv.toMap().value(QStringLiteral("key")).toString() == m_upstreamSkillTier) {
                tierValid = true;
                break;
            }
        }
        if (!tierValid) {
            m_upstreamSkillTier.clear();
            filterChanged = true;
        }
    }
    if (filterChanged)
        emit upstreamFilterChanged();
    if (forceNotify || m_hasProblems != prevHasProblems || m_hasSkills != prevHasSkills
        || m_hasAssets != prevHasAssets || m_upstreamCategories != prevCategories
        || m_upstreamSkillSources != prevSkillSources
        || m_upstreamSkillTiers != prevSkillTiers) {
        emit activePackChanged();
    }
    reloadUpstreamList();
    loadSelectedUpstreamDetail();
}

void Backend::computeStatus(const QVariantMap &remoteUpdateOverride) {
    const bool prevHasProblems = m_hasProblems;
    const bool prevHasSkills = m_hasSkills;
    const bool prevHasAssets = m_hasAssets;
    const QVariantList prevCategories = m_upstreamCategories;
    bool upReopened = reopenUpstreamIfChanged();

    bool upExists = false;
    qint64 upSizeBytes = 0;
    bool upOk = false;
    QString upSha;
    QHash<QString, QString> meta;
    QString upSchemaErr;
    bool upSchemaOk = false;
    bool registeredCliOk = m_activePack.cliPath.isEmpty();
    QString cliVerifyErr;
    bool upConsistent = false;
    const QByteArray encodedUp = m_activePack.upstreamDb.isEmpty() ? QByteArray() : QFile::encodeName(m_activePack.upstreamDb);

    // F98: Check stat consistency across quick_check, SHA-256, schema/meta, and CLI verification on EVERY pass.
    for (int pass = 0; pass < 3; ++pass) {
        const QFileInfo upFi(m_activePack.upstreamDb);
        upExists = upFi.exists() && upFi.isFile();
        upSizeBytes = upExists ? upFi.size() : 0;
        upOk = upExists && quickCheckDb(m_activePack.upstreamDb);
        upSha = upExists ? computeFileSha256(m_activePack.upstreamDb) : QString();

        meta.clear();
        upSchemaErr.clear();
        upSchemaOk = false;
        if (m_upstreamOpen) {
            QSqlDatabase up = QSqlDatabase::database(m_upConnName);
            const bool requireFull = !m_activePack.packRoot.trimmed().isEmpty() || !m_activePack.cliPath.trimmed().isEmpty();
            upSchemaOk = validateUpstreamSchemaAndContent(up, &meta, &upSchemaErr, requireFull);
        }
        cliVerifyErr.clear();
        registeredCliOk = m_activePack.cliPath.isEmpty()
            || verifyRegisteredCliPath(m_activePack.cliPath, m_activePack.packRoot, m_activePack.upstreamDb,
                                       meta.value("skill_name"), meta.value("cli_name"), nullptr, &cliVerifyErr,
                                       upSchemaOk ? &meta : nullptr, m_activePack.id);

        if (encodedUp.isEmpty()) {
            upConsistent = true;
            break;
        }
        struct stat st {};
        if (::stat(encodedUp.constData(), &st) == 0 && S_ISREG(st.st_mode)) {
            const QPair<quint64, quint64> curDevIno(static_cast<quint64>(st.st_dev), static_cast<quint64>(st.st_ino));
            const qint64 curSize = static_cast<qint64>(st.st_size);
            const QPair<qint64, qint64> curMtime(static_cast<qint64>(st.st_mtim.tv_sec), static_cast<qint64>(st.st_mtim.tv_nsec));
            if (m_upstreamOpen && curDevIno == m_upConnDevIno && curSize == m_upConnSize && curMtime == m_upConnMtime) {
                upConsistent = true;
                break;
            }
        } else if (!upExists && !m_upstreamOpen) {
            upConsistent = true;
            break;
        }
        if (reopenUpstreamIfChanged())
            upReopened = true;
    }

    if (!upConsistent) {
        if (QSqlDatabase::contains(m_upConnName)) {
            {
                QSqlDatabase up = QSqlDatabase::database(m_upConnName);
                up.close();
            }
            QSqlDatabase::removeDatabase(m_upConnName);
        }
        m_upstreamOpen = false;
        m_hasProblems = false;
        m_hasSkills = false;
        m_hasAssets = false;
        m_upConnDevIno = qMakePair<quint64, quint64>(0, 0);
        m_upConnSize = -1;
        m_upConnMtime = qMakePair<qint64, qint64>(0, 0);
        upOk = false;
        upSchemaOk = false;
        registeredCliOk = false;
        upSha.clear();
        meta.clear();
        upSchemaErr = QStringLiteral("upstream.db changed during status check");
        upReopened = true;
    }

    const QFileInfo upFi(m_activePack.upstreamDb);
    const QString upSchemaVer = meta.value("schema_version");
    const QString corpusSha = meta.value("corpus_sha256");

    const QFileInfo locFi(m_activePack.localDb);
    const bool locExists = locFi.exists();
    QString locPathErr;
    const bool locNameOk = m_activePack.localDb.isEmpty() || locFi.fileName() == QStringLiteral("local.db");
    const bool locSafe = m_activePack.localDb.isEmpty() || verifySafeSqliteAndSidecars(m_activePack.localDb, &locPathErr);
    QString aliasErr;
    const QStringList discoveredUpstreams = collectDiscoverableUpstreamPaths();
    const bool locAlias = !checkPackPathAliases(m_activePack.id, m_activePack.upstreamDb, m_activePack.localDb,
                                                m_packRecords, discoveredUpstreams, m_registryPath, &aliasErr);
    const QByteArray encodedLoc = m_activePack.localDb.isEmpty() ? QByteArray() : QFile::encodeName(m_activePack.localDb);
    auto liveLocalDevIno = [&]() -> QPair<quint64, quint64> {
        if (encodedLoc.isEmpty())
            return {0, 0};
        struct stat st {};
        if (::lstat(encodedLoc.constData(), &st) != 0 || !S_ISREG(st.st_mode))
            return {0, 0};
        return {static_cast<quint64>(st.st_dev), static_cast<quint64>(st.st_ino)};
    };
    const QPair<quint64, quint64> locPreDevIno = locExists ? liveLocalDevIno() : qMakePair<quint64, quint64>(0, 0);
    const bool locIdentityMatches = !locExists
        ? !m_localOpen
        : (m_localOpen && m_localConnDevIno.second != 0 && locPreDevIno == m_localConnDevIno);
    bool locOk = locNameOk && locSafe && !locAlias && locIdentityMatches;
    int nOv = 0, nDev = 0, nEnv = 0, nLog = 0, nArch = 0, nLinked = 0;
    if (locExists && locOk && m_localOpen) {
        QSqlDatabase loc = QSqlDatabase::database(m_locConnName);
        QSqlQuery q(loc);
        if (!q.exec("BEGIN DEFERRED")) {
            locOk = false;
        } else {
            bool txActive = true;
            auto endReadTx = qScopeGuard([&] {
                if (txActive)
                    QSqlQuery(loc).exec("ROLLBACK");
            });
            bool qcOk = false;
            if (q.exec("PRAGMA quick_check")) {
                int rows = 0;
                QString firstVal;
                while (q.next()) {
                    if (rows == 0)
                        firstVal = q.value(0).toString();
                    ++rows;
                }
                qcOk = (rows == 1 && firstVal == QStringLiteral("ok"));
            }
            bool countOk = qcOk;
            QSet<QString> entCols;
            if (countOk && q.exec("PRAGMA table_info(local_entries)")) {
                while (q.next())
                    entCols.insert(q.value(1).toString());
            } else {
                countOk = false;
            }
            QString rowErr;
            if (countOk && !validateLocalEntriesTypesAndActive(loc, entCols, &rowErr)) {
                countOk = false;
                if (!rowErr.isEmpty())
                    setLastError(rowErr);
            }
            if (countOk && !verifyLocalFtsParity(loc, &rowErr)) {
                countOk = false;
                if (!rowErr.isEmpty())
                    setLastError(rowErr);
            }
            if (countOk && q.exec("SELECT kind, count(*) FROM local_entries WHERE active = 1 GROUP BY kind")) {
                while (q.next()) {
                    const QString k = q.value(0).toString();
                    if (k == "override") nOv = q.value(1).toInt();
                    else if (k == "device") nDev = q.value(1).toInt();
                    else if (k == "env") nEnv = q.value(1).toInt();
                    else if (k == "logbook") nLog = q.value(1).toInt();
                }
            } else {
                countOk = false;
            }
            if (countOk && q.exec("SELECT count(*) FROM local_entries WHERE active = 0") && q.next())
                nArch = q.value(0).toInt();
            else
                countOk = false;
            if (countOk && q.exec("SELECT count(*) FROM local_entries WHERE active = 1 AND source_slug != ''") && q.next())
                nLinked = q.value(0).toInt();
            else
                countOk = false;
            QSqlQuery(loc).exec("ROLLBACK");
            txActive = false;
            const QPair<quint64, quint64> locPostDevIno = liveLocalDevIno();
            if (!countOk || locPostDevIno != m_localConnDevIno) {
                locOk = false;
                nOv = nDev = nEnv = nLog = nArch = nLinked = 0;
            }
        }
    }

    // F13: Check installed routers and installed ~/.local/bin/<cli_name> against verified pack_root.
    QStringList expected;
    for (const QString &r : m_activePack.expectedRouters.split(',', Qt::SkipEmptyParts)) {
        const QString tr = r.trimmed();
        if (isValidSlug(tr) && !expected.contains(tr))
            expected << tr;
    }
    if (expected.isEmpty() && upSchemaOk && !meta.value(QStringLiteral("expected_routers_json")).isEmpty()) {
        const QString fbRouters = parseExpectedRoutersMeta(meta);
        for (const QString &r : fbRouters.split(',', Qt::SkipEmptyParts)) {
            const QString tr = r.trimmed();
            if (isValidSlug(tr) && !expected.contains(tr))
                expected << tr;
        }
    }
    const QString skillsDir = QDir::homePath() + "/.agents/skills";
    QString effectivePackRoot = m_activePack.packRoot;
    if (effectivePackRoot.isEmpty() && !m_activePack.upstreamDb.isEmpty())
        effectivePackRoot = recoverRenderedPackRoot(m_activePack.upstreamDb);
    const bool hasRenderedPackRoot = !effectivePackRoot.isEmpty() && isRenderedPackRootDir(effectivePackRoot);
    const bool hasVerifiedPackRoot = !effectivePackRoot.isEmpty() && isValidPackRootDir(effectivePackRoot);
    const QString canonPackRoot = (hasRenderedPackRoot || hasVerifiedPackRoot)
        ? QFileInfo(effectivePackRoot).canonicalFilePath()
        : QString();
    const QString mainSkill = meta.value("skill_name");
    const QString cliName = meta.value("cli_name");
    const QString metaPackId = meta.value("pack_id");
    const bool packIdMatchOk = metaPackId.isEmpty() || metaPackId == m_activePack.id;

    int installedRouters = 0;
    QStringList missingRouters;
    for (const QString &r : expected) {
        const QString routerFile = skillsDir + "/" + r + "/SKILL.md";
        bool routerOk = false;
        if (hasVerifiedPackRoot && QFileInfo::exists(routerFile)) {
            const QString canonTarget = QFileInfo(routerFile).canonicalFilePath();
            const QString expectedRouter = canonPackRoot + "/routers/" + r + "/SKILL.md";
            const QString expectedMain = canonPackRoot + "/" + mainSkill + "/SKILL.md";
            routerOk = !canonTarget.isEmpty()
                && (canonTarget == expectedRouter
                    || (!mainSkill.isEmpty() && r == mainSkill && canonTarget == expectedMain));
        }
        if (routerOk)
            ++installedRouters;
        else
            missingRouters << r;
    }

    bool cliLinkOk = true;
    if (!cliName.isEmpty() && isValidSlug(cliName)) {
        const QString homeBin = QDir::homePath() + "/.local/bin/" + cliName;
        const QString canonBin = QFileInfo::exists(homeBin) ? QFileInfo(homeBin).canonicalFilePath() : QString();
        if (!hasVerifiedPackRoot || canonBin.isEmpty()) {
            cliLinkOk = false;
        } else if (!mainSkill.isEmpty()) {
            cliLinkOk = (canonBin == canonPackRoot + "/" + mainSkill + "/scripts/" + cliName);
        } else if (!m_activePack.cliPath.isEmpty()) {
            cliLinkOk = (canonBin == QFileInfo(m_activePack.cliPath).canonicalFilePath());
        } else {
            cliLinkOk = canonBin.startsWith(canonPackRoot + "/") && canonBin.endsWith("/scripts/" + cliName);
        }
    }

    bool manifestMatchOk = effectivePackRoot.isEmpty();
    bool manifestValidForAbsentUp = effectivePackRoot.isEmpty();
    if (hasRenderedPackRoot) {
        const ManifestPackIdentity mf = readPackManifestIdentity(canonPackRoot);
        const QFileInfo skillDirFi(canonPackRoot + "/" + mainSkill);
        const QString canonUp = upExists ? upFi.canonicalFilePath() : QString();
        const bool upSkillPathOk = canonUp.isEmpty() || !canonUp.startsWith(canonPackRoot + "/")
            || canonUp == (canonPackRoot + "/" + mainSkill + "/data/upstream.db");
        const bool baseManifestOk = mf.loaded
            && !mf.manifestInvalid
            && !mf.packId.isEmpty()
            && isValidPackId(mf.packId)
            && mf.packId == m_activePack.id;
        manifestValidForAbsentUp = hasVerifiedPackRoot
            && baseManifestOk
            && (mf.skillName.isEmpty() || isValidSlug(mf.skillName))
            && (mf.cliName.isEmpty() || isValidSlug(mf.cliName));
        manifestMatchOk = baseManifestOk
            && isValidPackId(metaPackId)
            && metaPackId == m_activePack.id
            && isValidSlug(mainSkill)
            && skillDirFi.exists()
            && skillDirFi.isDir()
            && !skillDirFi.isSymLink()
            && upSkillPathOk
            && isValidSlug(cliName)
            && metaPackId == mf.packId
            && (mf.skillName.isEmpty() || mainSkill == mf.skillName)
            && (mf.cliName.isEmpty() || cliName == mf.cliName);
    }

    bool repoDirMatchOk = true;
    QString resolvedRepoDir;
    if (!effectivePackRoot.isEmpty() || !m_activePack.cliPath.trimmed().isEmpty()) {
        const QString regRepoDir = m_activePack.repoDir.trimmed();
        bool repoMfInvalid = false;
        bool repoGitTimedOut = false;
        bool repoUnresolved = false;
        resolvedRepoDir = (!hasRenderedPackRoot || canonPackRoot.isEmpty())
            ? QString()
            : detectSourceRepoDirForPack(effectivePackRoot, m_activePack.cliPath,
                                         &repoMfInvalid, &repoGitTimedOut, &repoUnresolved, true);
        if (repoMfInvalid || repoGitTimedOut || repoUnresolved) {
            repoDirMatchOk = false;
        } else if (!regRepoDir.isEmpty()) {
            repoDirMatchOk = !resolvedRepoDir.isEmpty()
                && canonicalPathForCompare(resolvedRepoDir) == canonicalPathForCompare(regRepoDir);
        }
    }

    const bool packIdentityValid = (upExists
        ? (upOk && upSchemaOk && packIdMatchOk && registeredCliOk && manifestMatchOk)
        : (registeredCliOk && manifestValidForAbsentUp))
        && repoDirMatchOk;
    const QString curUpGen = !upExists
        ? upstreamFileGeneration(m_activePack.upstreamDb)
        : ((upConsistent && upOk) ? activeUpstreamGeneration() : QString());
    const bool cachedGenMatches = !m_activePackId.isEmpty()
        && !curUpGen.isEmpty()
        && m_cachedUpstreamGenByPack.value(m_activePackId) == curUpGen;
    const QString curResolvedRepoDir = canonicalPathForCompare(resolvedRepoDir);
    bool invalidateCachedUpdate = !upConsistent || !packIdentityValid || (upReopened && !cachedGenMatches);
    if (!m_activePackId.isEmpty() && m_cachedUpstreamGenByPack.contains(m_activePackId)
        && m_cachedUpstreamGenByPack.value(m_activePackId) != curUpGen) {
        invalidateCachedUpdate = true;
    }
    if (!m_activePackId.isEmpty() && m_cachedUpdateRepoDirByPack.contains(m_activePackId)
        && m_cachedUpdateRepoDirByPack.value(m_activePackId) != curResolvedRepoDir) {
        invalidateCachedUpdate = true;
    }
    if (invalidateCachedUpdate && !m_activePackId.isEmpty()) {
        m_cachedUpdateByPack.remove(m_activePackId);
        m_cachedUpstreamGenByPack.remove(m_activePackId);
        m_cachedUpdateRepoDirByPack.remove(m_activePackId);
    } else if (!m_activePackId.isEmpty() && !curUpGen.isEmpty() && m_cachedUpdateByPack.contains(m_activePackId)
               && !m_cachedUpstreamGenByPack.contains(m_activePackId)) {
        m_cachedUpstreamGenByPack.insert(m_activePackId, curUpGen);
    }

    const QVariantMap updateInfo = invalidateCachedUpdate
        ? QVariantMap{}
        : (remoteUpdateOverride.isEmpty()
               ? m_cachedUpdateByPack.value(m_activePackId)
               : remoteUpdateOverride);
    const QString updateState = updateInfo.value("state", "unchecked").toString();

    const bool prevUpstreamHealthy = m_upstreamHealthy;
    const bool newUpstreamHealthy = upExists && upOk && upSchemaOk && packIdMatchOk && registeredCliOk && manifestMatchOk;
    if (m_upstreamHealthy != newUpstreamHealthy) {
        m_upstreamHealthy = newUpstreamHealthy;
        if (!m_upstreamHealthy) {
            m_hasProblems = false;
            m_hasSkills = false;
            m_hasAssets = false;
            m_upstreamItems.clear();
            m_selectedUpstreamId.clear();
            m_selectedUpstream.clear();
            emit upstreamListChanged();
            emit selectedUpstreamChanged();
        }
    }
    bool restoredHealthySections = false;
    if (m_upstreamHealthy && (!prevUpstreamHealthy || (!m_hasProblems && !m_hasSkills && !m_hasAssets))) {
        populateUpstreamSections();
        restoredHealthySections = true;
    }

    if (upReopened || restoredHealthySections || m_hasProblems != prevHasProblems || m_hasSkills != prevHasSkills || m_hasAssets != prevHasAssets)
        syncUpstreamFiltersAndNotify(prevHasProblems, prevHasSkills, prevHasAssets, prevCategories, upReopened || restoredHealthySections);

    QString health = QStringLiteral("healthy");
    if (!upExists || !upOk || !upSchemaOk || !packIdMatchOk || !locOk || !registeredCliOk || !manifestMatchOk || !repoDirMatchOk)
        health = QStringLiteral("degraded");
    else if ((!expected.isEmpty() && installedRouters < expected.size()) || !cliLinkOk)
        health = QStringLiteral("incomplete-install");
    else if (updateState == "update-available" || updateState == "rebuild-needed")
        health = updateState;

    const QString productVer = meta.value("product_version", meta.value("omarchy_version", ""));

    m_packStatus = QVariantMap{
        {"packId", m_activePack.id},
        {"packName", m_activePack.name},
        {"health", health},
        {"upstreamPath", m_activePack.upstreamDb},
        {"upstreamExists", upExists},
        {"upstreamSizeBytes", upSizeBytes},
        {"upstreamSha256", upSha},
        {"corpusSha256", corpusSha},
        {"upstreamIntegrityOk", upOk && upSchemaOk},
        {"upstreamSchemaOk", upSchemaOk},
        {"upstreamSchemaVersion", upSchemaVer},
        {"productVersion", productVer},
        {"omarchyVersion", meta.value("omarchy_version", "")},
        {"gitCommit", meta.value("git_commit", "")},
        {"builtAt", meta.value("built_at", "")},
        {"corpusCount", meta.value("corpus_count", "0").toInt()},
        {"skillCount", meta.value("skill_count", "0").toInt()},
        {"docCount", meta.value("doc_count", "0").toInt()},
        {"assetCount", meta.value("asset_count", "0").toInt()},
        {"upstreamRepo", m_activePack.upstreamRepo},
        {"packRoot", m_activePack.packRoot},
        {"repoDir", m_activePack.repoDir},
        {"cliPath", m_activePack.cliPath},
        {"localPath", m_activePack.localDb},
        {"localExists", locExists},
        {"localSizeBytes", locExists ? locFi.size() : 0},
        {"localIntegrityOk", locOk},
        {"overrideCount", nOv},
        {"deviceCount", nDev},
        {"envCount", nEnv},
        {"logbookCount", nLog},
        {"archivedCount", nArch},
        {"linkedCount", nLinked},
        {"localActiveTotal", nOv + nDev + nEnv + nLog},
        {"routersInstalled", installedRouters},
        {"routersExpected", expected.size()},
        {"missingRouters", missingRouters.join(", ")},
        {"updateState", updateState},
        {"remoteHead", updateInfo.value("remote_head", "").toString()},
        {"localRepoHead", updateInfo.value("local_repo_head", "").toString()},
        {"updateError", updateInfo.value("error", "").toString()},
    };
    emit statusChanged();
}

void Backend::refreshAll() {
    loadPacksFromRegistry();
    bool found = false;
    for (const PackRecord &rec : m_packRecords) {
        if (rec.id == m_activePackId) {
            m_activePack = rec;
            m_activePackName = rec.name;
            found = true;
            break;
        }
    }
    if (!found && !m_packRecords.isEmpty()) {
        selectPack(m_packRecords.first().id);
        return;
    }
    if (!found) {
        clearActivePackState();
        computeStatus();
        return;
    }
    const bool prevHasProblems = m_hasProblems;
    const bool prevHasSkills = m_hasSkills;
    const bool prevHasAssets = m_hasAssets;
    const QVariantList prevCategories = m_upstreamCategories;
    openActivePackDatabases();
    syncUpstreamFiltersAndNotify(prevHasProblems, prevHasSkills, prevHasAssets, prevCategories, false);
    reloadLocalList();
    computeStatus();
}

void Backend::runVerifyHash() {
    computeStatus();
    const QString sha = m_packStatus.value("upstreamSha256").toString();
    const QString corpusSha = m_packStatus.value("corpusSha256").toString();
    const bool upOk = m_packStatus.value("upstreamIntegrityOk").toBool();
    const bool upSchemaOk = m_packStatus.value("upstreamSchemaOk").toBool();
    const bool locOk = m_packStatus.value("localIntegrityOk").toBool();
    appendLog(QStringLiteral("[%1] Calculated upstream.db sha256=%2 (no trusted file digest to compare) | "
                             "schema_version=%3 quick_check=%4 | corpus_sha256=%5 | local.db quick_check=%6")
                  .arg(utcNow(),
                       sha.isEmpty() ? "missing" : sha,
                       upSchemaOk ? "1" : m_packStatus.value("upstreamSchemaVersion").toString(),
                       upOk ? "ok" : "FAIL",
                       corpusSha.isEmpty() ? "n/a" : corpusSha,
                       locOk ? "ok" : "FAIL"));
    if (upOk && upSchemaOk && locOk)
        setNotice(QStringLiteral("Integrity checked; upstream SHA-256 calculated"));
    else if (!upSchemaOk)
        setNotice(QStringLiteral("Upstream schema_version check failed"));
    else
        setNotice(QStringLiteral("Database integrity check failed"));
}

void Backend::invalidateUpdateCacheForPackAndCheckout(const QString &packId, const QString &repoDir) {
    QString cleanRepo = repoDir.trimmed();
    if (cleanRepo.isEmpty() && !packId.isEmpty())
        cleanRepo = m_cachedUpdateRepoDirByPack.value(packId).trimmed();
    if (!packId.isEmpty()) {
        m_cachedUpdateByPack.remove(packId);
        m_cachedUpstreamGenByPack.remove(packId);
        m_cachedUpdateRepoDirByPack.remove(packId);
    }
    if (cleanRepo.isEmpty())
        return;
    const QString canonRepo = canonicalPathForCompare(cleanRepo);
    if (canonRepo.isEmpty())
        return;
    QSet<QString> matchedIds;
    for (const PackRecord &rec : m_packRecords) {
        if (rec.id.isEmpty())
            continue;
        const bool regMatch = !rec.repoDir.trimmed().isEmpty()
            && canonicalPathForCompare(rec.repoDir.trimmed()) == canonRepo;
        const bool cachedMatch = m_cachedUpdateRepoDirByPack.value(rec.id) == canonRepo;
        if (regMatch || cachedMatch)
            matchedIds.insert(rec.id);
    }
    for (auto it = m_cachedUpdateRepoDirByPack.constBegin(); it != m_cachedUpdateRepoDirByPack.constEnd(); ++it) {
        if (it.value() == canonRepo)
            matchedIds.insert(it.key());
    }
    if (!m_activePack.id.isEmpty()) {
        const bool regMatch = !m_activePack.repoDir.trimmed().isEmpty()
            && canonicalPathForCompare(m_activePack.repoDir.trimmed()) == canonRepo;
        const bool cachedMatch = m_cachedUpdateRepoDirByPack.value(m_activePack.id) == canonRepo;
        if (regMatch || cachedMatch)
            matchedIds.insert(m_activePack.id);
    }
    for (const QString &id : matchedIds) {
        m_cachedUpdateByPack.remove(id);
        m_cachedUpstreamGenByPack.remove(id);
        m_cachedUpdateRepoDirByPack.remove(id);
    }
}

void Backend::startProcess(const QString &action, const QString &program, const QStringList &args,
                           bool parseStatusJson, bool reloadUpstreamAfter, bool reloadLocalAfter,
                           bool isVerifiedInstaller) {
    if (m_busy || m_auditBusy)
        return;
    auto clearUpdateCacheOnPreflightFail = [&]() {
        if (parseStatusJson && !m_activePackId.isEmpty()) {
            m_cachedUpdateByPack.remove(m_activePackId);
            m_cachedUpstreamGenByPack.remove(m_activePackId);
            m_cachedUpdateRepoDirByPack.remove(m_activePackId);
            computeStatus();
        }
    };
    if (m_activePack.id.isEmpty() || m_activePack.upstreamDb.isEmpty() || m_activePack.localDb.isEmpty()) {
        const QString err = QStringLiteral("No active pack with valid database paths selected");
        clearUpdateCacheOnPreflightFail();
        appendLog(err);
        setLastError(err);
        setNotice(err);
        return;
    }
    const QFileInfo progFi(program);
    if (program.isEmpty() || !progFi.exists() || !progFi.isFile() || !progFi.isExecutable()) {
        const QString err = QStringLiteral("Missing or non-executable CLI for %1").arg(action);
        clearUpdateCacheOnPreflightFail();
        appendLog(QStringLiteral("Cannot run %1: CLI binary not configured or missing (%2).").arg(action, program));
        setLastError(err);
        setNotice(err);
        return;
    }
    if (QFileInfo(m_activePack.localDb).fileName() != QStringLiteral("local.db")) {
        const QString err = QStringLiteral("Refusing maintenance: local_db must end in local.db (%1)").arg(m_activePack.localDb);
        clearUpdateCacheOnPreflightFail();
        appendLog(err);
        setLastError(err);
        setNotice(err);
        return;
    }
    QString aliasErr;
    const QStringList discoveredUpstreams = collectDiscoverableUpstreamPaths();
    if (!checkPackPathAliases(m_activePack.id, m_activePack.upstreamDb, m_activePack.localDb,
                              m_packRecords, discoveredUpstreams, m_registryPath, &aliasErr)) {
        clearUpdateCacheOnPreflightFail();
        appendLog(aliasErr);
        setLastError(aliasErr);
        setNotice(aliasErr);
        return;
    }

    const QHash<QString, QString> meta = readActiveUpstreamMeta();
    const ManifestPackIdentity mf = !m_activePack.packRoot.isEmpty()
        ? readPackManifestIdentity(QFileInfo(m_activePack.packRoot).canonicalFilePath())
        : ManifestPackIdentity{};
    const QString expectedSkill = !meta.value("skill_name").isEmpty()
        ? meta.value("skill_name")
        : mf.skillName;
    const QString expectedCli = !meta.value("cli_name").isEmpty()
        ? meta.value("cli_name")
        : mf.cliName;
    if (!isVerifiedInstaller) {
        QString cliErr;
        if (!verifyRegisteredCliPath(program, m_activePack.packRoot, m_activePack.upstreamDb,
                                     expectedSkill, expectedCli, nullptr, &cliErr, nullptr, m_activePack.id)) {
            clearUpdateCacheOnPreflightFail();
            appendLog(cliErr);
            setLastError(cliErr);
            setNotice(cliErr);
            return;
        }
    }

    m_busy = true;
    m_busyAction = action;
    m_procStdout.clear();
    m_procStdoutTruncated = false;
    m_procPackId = m_activePackId;
    m_procUpstreamDb = m_activePack.upstreamDb;
    m_procLocalDb = m_activePack.localDb;
    m_procPackRecord = m_activePack;
    m_procUpstreamGen = upstreamFileGeneration(m_activePack.upstreamDb);
    m_procParseStatusJson = parseStatusJson;
    m_procReloadUpstream = reloadUpstreamAfter;
    m_procReloadLocal = reloadLocalAfter;
    m_procLocker = std::make_unique<QEventLoopLocker>();
    emit busyChanged();

    QProcessEnvironment env = QProcessEnvironment::systemEnvironment();
    stripGitOverrideEnv(env);
    // F12: strip all inherited *_UPSTREAM_DB and *_LOCAL_DIR vars before injecting active pack paths.
    const QStringList existingKeys = env.keys();
    for (const QString &k : existingKeys) {
        const QString upper = k.toUpper();
        if (upper.endsWith(QStringLiteral("_UPSTREAM_DB")) || upper.endsWith(QStringLiteral("_LOCAL_DIR")))
            env.remove(k);
    }

    const QString localDir = QFileInfo(m_activePack.localDb).absolutePath();
    env.insert("OPINIONATED_UPSTREAM_DB", m_activePack.upstreamDb);
    env.insert("TDOS_UPSTREAM_DB", m_activePack.upstreamDb);
    env.insert("OPINIONATED_LOCAL_DIR", localDir);
    env.insert("TDOS_LOCAL_DIR", localDir);
    env.insert("OPINIONATED_REGISTRY_DB", m_registryPath);

    QString envPrefix = meta.value("env_prefix").trimmed();
    if (!isValidEnvPrefix(envPrefix))
        envPrefix = mf.envPrefix;
    if (!isValidEnvPrefix(envPrefix) && !isVerifiedInstaller)
        envPrefix = deriveEnvPrefix(QFileInfo(program).baseName());
    if (!isValidEnvPrefix(envPrefix) && !expectedCli.isEmpty())
        envPrefix = deriveEnvPrefix(expectedCli);
    if (isValidEnvPrefix(envPrefix) && envPrefix != QStringLiteral("OPINIONATED") && envPrefix != QStringLiteral("TDOS")) {
        env.insert(envPrefix + "_UPSTREAM_DB", m_activePack.upstreamDb);
        env.insert(envPrefix + "_LOCAL_DIR", localDir);
    }
    m_proc.setProcessEnvironment(env);

    appendLog(QStringLiteral("$ %1 %2").arg(QFileInfo(program).fileName(), args.join(' ')));
    m_procTimeout.start();
    m_proc.start(program, args);
    if (t_afterMaintenanceProcStartHook) {
        auto hook = std::move(t_afterMaintenanceProcStartHook);
        t_afterMaintenanceProcStartHook = nullptr;
        hook();
    }
}

bool Backend::revalidateActivePackRegistrationForMaintenance(const std::function<void()> &onValidated, QString *errOut) {
    if (m_busy || m_auditBusy || m_activePackId.isEmpty())
        return false;
    if (t_beforeMaintenanceLockAcquireHook) {
        auto hook = std::move(t_beforeMaintenanceLockAcquireHook);
        t_beforeMaintenanceLockAcquireHook = nullptr;
        hook();
    }
    AdvisoryFileLock regLock;
    QString lockErr;
    if (!regLock.lockForRegistry(m_registryPath, &lockErr)) {
        if (errOut)
            *errOut = lockErr.isEmpty() ? QStringLiteral("Failed locking registry database") : lockErr;
        return false;
    }
    if (!revalidateRegistryConnLocked(&lockErr)) {
        if (errOut)
            *errOut = lockErr.isEmpty() ? QStringLiteral("Registry database is not verified") : lockErr;
        return false;
    }
    const PackRecord beforeActive = m_activePack;
    loadPacksFromRegistry();
    PackRecord reloadedActive;
    for (const PackRecord &rec : m_packRecords) {
        if (rec.id == m_activePackId) {
            reloadedActive = rec;
            break;
        }
    }
    if (reloadedActive.id.isEmpty()) {
        if (m_editorDirty) {
            m_pendingActivePackReload = true;
            m_activePack.cliPath.clear();
            m_activePack.packRoot.clear();
            m_activePack.packRootExplicit = false;
            m_activePack.repoDir.clear();
            m_activePack.upstreamRepo.clear();
            m_activePack.expectedRouters.clear();
            emit activePackChanged();
        } else {
            regLock.unlock();
            reconcileActivePackAfterRegistryReload(m_activePackId);
        }
        if (errOut)
            *errOut = QStringLiteral("Active pack is no longer registered");
        return false;
    }
    if (!packRegistrationsEqual(reloadedActive, beforeActive)) {
        const bool activeDbPathsMatch = reloadedActive.upstreamDb == beforeActive.upstreamDb
            && reloadedActive.localDb == beforeActive.localDb;
        if (m_editorDirty && !activeDbPathsMatch) {
            m_pendingActivePackReload = true;
            m_activePack.name = reloadedActive.name;
            m_activePackName = reloadedActive.name;
            m_activePack.description = reloadedActive.description;
            m_activePack.cliPath = reloadedActive.cliPath;
            m_activePack.packRoot = reloadedActive.packRoot;
            m_activePack.packRootExplicit = reloadedActive.packRootExplicit;
            m_activePack.repoDir = reloadedActive.repoDir;
            m_activePack.upstreamRepo = reloadedActive.upstreamRepo;
            m_activePack.expectedRouters = reloadedActive.expectedRouters;
            emit activePackChanged();
        } else if (m_editorDirty) {
            m_activePack = reloadedActive;
            m_activePackName = reloadedActive.name;
            emit activePackChanged();
            computeStatus(m_cachedUpdateByPack.value(m_activePackId));
        } else {
            regLock.unlock();
            selectPack(m_activePackId);
        }
        if (errOut) {
            *errOut = reloadedActive.cliPath.isEmpty()
                ? QStringLiteral("Missing or non-executable CLI: registration was cleared externally")
                : QStringLiteral("Pack registration changed externally; reloaded active pack before maintenance");
        }
        return false;
    }
    if (t_beforeMaintenanceLaunchHook) {
        auto launchHook = std::move(t_beforeMaintenanceLaunchHook);
        t_beforeMaintenanceLaunchHook = nullptr;
        launchHook();
    }
    if (onValidated)
        onValidated();
    return true;
}

void Backend::runDiscoverSave() {
    QString regErr;
    if (!revalidateActivePackRegistrationForMaintenance([this]() {
            startProcess("Host discovery", m_activePack.cliPath, {"discover", "--save"}, false, false, true);
        }, &regErr)) {
        if (!regErr.isEmpty()) {
            appendLog(regErr);
            setLastError(regErr);
            setNotice(regErr);
        }
    }
}

void Backend::runCheckUpdates() {
    if (m_busy || m_auditBusy)
        return;
    const QString requestedPackId = m_activePackId;
    QString regErr;
    if (!revalidateActivePackRegistrationForMaintenance([this]() {
            startProcess("Check upstream updates", m_activePack.cliPath, {"status", "--check-upstream", "--json"}, true, false, false);
        }, &regErr)) {
        if (!requestedPackId.isEmpty()) {
            m_cachedUpdateByPack.remove(requestedPackId);
            m_cachedUpstreamGenByPack.remove(requestedPackId);
            m_cachedUpdateRepoDirByPack.remove(requestedPackId);
            if (m_activePackId == requestedPackId)
                computeStatus();
        }
        if (!regErr.isEmpty()) {
            appendLog(regErr);
            setLastError(regErr);
            setNotice(regErr);
        }
    }
}

void Backend::runApplyUpdate(bool pullFirst) {
    QString regErr;
    if (!revalidateActivePackRegistrationForMaintenance([this, pullFirst]() {
            const QString actionLabel = pullFirst
                ? QStringLiteral("Pull and rebuild upstream.db")
                : QStringLiteral("Rebuild upstream.db");
            const QString canonRoot = resolveCanonicalPackRoot(m_activePack.packRoot, m_activePack.cliPath);
            ManifestPackIdentity mf;
            if (!canonRoot.isEmpty())
                mf = readPackManifestIdentity(canonRoot);
            if (mf.manifestInvalid) {
                m_cachedUpdateByPack.remove(m_activePackId);
                m_cachedUpstreamGenByPack.remove(m_activePackId);
                m_cachedUpdateRepoDirByPack.remove(m_activePackId);
                computeStatus();
                const QString errMsg = QStringLiteral("%1 refused: pack manifest is unreadable or invalid").arg(actionLabel);
                appendLog(errMsg + QLatin1Char('.'));
                setLastError(errMsg);
                setNotice(errMsg);
                return;
            }
            const QString verifiedUpstreamRepo = (mf.loaded && mf.hasPackConfig)
                ? mf.upstreamRepo.trimmed()
                : readUpstreamMeta(m_activePack.upstreamDb).value(QStringLiteral("upstream_repo")).trimmed();
            const QString regUpstreamRepo = m_activePack.upstreamRepo.trimmed();
            if (verifiedUpstreamRepo != regUpstreamRepo) {
                m_cachedUpdateByPack.remove(m_activePackId);
                m_cachedUpstreamGenByPack.remove(m_activePackId);
                m_cachedUpdateRepoDirByPack.remove(m_activePackId);
                computeStatus();
                const QString errMsg = QStringLiteral("%1 refused: verified upstream_repo '%2' does not match registered '%3'")
                                           .arg(actionLabel, verifiedUpstreamRepo, regUpstreamRepo);
                appendLog(errMsg + QLatin1Char('.'));
                setLastError(errMsg);
                setNotice(QStringLiteral("%1 refused: mismatched upstream_repo").arg(actionLabel));
                return;
            }
            const QString regRepoDir = m_activePack.repoDir.trimmed();
            bool manifestInvalid = false;
            bool gitTimedOut = false;
            bool declaredPackDirUnresolved = false;
            const QString resolvedRepoDir = detectSourceRepoDirForPack(
                m_activePack.packRoot, m_activePack.cliPath,
                &manifestInvalid, &gitTimedOut, &declaredPackDirUnresolved);
            if (manifestInvalid || gitTimedOut || declaredPackDirUnresolved) {
                m_cachedUpdateByPack.remove(m_activePackId);
                m_cachedUpstreamGenByPack.remove(m_activePackId);
                m_cachedUpdateRepoDirByPack.remove(m_activePackId);
                computeStatus();
                const QString errMsg = manifestInvalid
                    ? QStringLiteral("%1 refused: pack manifest is unreadable or invalid").arg(actionLabel)
                    : (gitTimedOut
                           ? QStringLiteral("%1 refused: git repository verification timed out").arg(actionLabel)
                           : QStringLiteral("%1 refused: declared build_config.pack_dir is not a verified git checkout (repo_dir verification failed)").arg(actionLabel));
                appendLog(errMsg + QLatin1Char('.'));
                setLastError(errMsg);
                setNotice(gitTimedOut
                              ? QStringLiteral("%1 refused: git check timed out").arg(actionLabel)
                              : QStringLiteral("%1 refused: unverified repo_dir").arg(actionLabel));
                return;
            }
            if (!regRepoDir.isEmpty()) {
                if (resolvedRepoDir.isEmpty()
                    || canonicalPathForCompare(resolvedRepoDir) != canonicalPathForCompare(regRepoDir)) {
                    m_cachedUpdateByPack.remove(m_activePackId);
                    m_cachedUpstreamGenByPack.remove(m_activePackId);
                    m_cachedUpdateRepoDirByPack.remove(m_activePackId);
                    computeStatus();
                    const QString errMsg = QStringLiteral("%1 refused: resolved repo_dir '%2' does not match registered '%3'")
                                               .arg(actionLabel, resolvedRepoDir, regRepoDir);
                    appendLog(errMsg + QLatin1Char('.'));
                    setLastError(errMsg);
                    setNotice(QStringLiteral("%1 refused: mismatched repo_dir").arg(actionLabel));
                    return;
                }
            } else if (!resolvedRepoDir.isEmpty() || pullFirst) {
                m_cachedUpdateByPack.remove(m_activePackId);
                m_cachedUpstreamGenByPack.remove(m_activePackId);
                m_cachedUpdateRepoDirByPack.remove(m_activePackId);
                computeStatus();
                const QString errMsg = QStringLiteral("%1 refused: registered repo_dir is missing for checkout verification").arg(actionLabel);
                appendLog(errMsg + QLatin1Char('.'));
                setLastError(errMsg);
                setNotice(QStringLiteral("%1 refused: missing registered repo_dir").arg(actionLabel));
                return;
            }
            if (pullFirst && verifiedUpstreamRepo.isEmpty()) {
                m_cachedUpdateByPack.remove(m_activePackId);
                m_cachedUpstreamGenByPack.remove(m_activePackId);
                m_cachedUpdateRepoDirByPack.remove(m_activePackId);
                computeStatus();
                const QString errMsg = QStringLiteral("%1 refused: verified upstream_repo is required for pull").arg(actionLabel);
                appendLog(errMsg + QLatin1Char('.'));
                setLastError(errMsg);
                setNotice(QStringLiteral("%1 refused: missing upstream_repo").arg(actionLabel));
                return;
            }
            QStringList args = {"update", "--apply"};
            if (pullFirst)
                args << "--pull";
            if (!regRepoDir.isEmpty())
                args << QStringLiteral("--expected-repo-dir") << canonicalPathForCompare(regRepoDir);
            startProcess(actionLabel, m_activePack.cliPath, args, false, true, false);
        }, &regErr)) {
        if (!regErr.isEmpty()) {
            appendLog(regErr);
            setLastError(regErr);
            setNotice(regErr);
        }
    }
}

void Backend::runReinstallRouters() {
    QString regErr;
    if (!revalidateActivePackRegistrationForMaintenance([this]() {
            if (m_activePack.packRoot.isEmpty()) {
                const QString err = QStringLiteral("Pack packRoot is not configured; refusing install.sh");
                appendLog(err);
                setLastError(err);
                setNotice(QStringLiteral("install.sh requires a verified pack root"));
                return;
            }
            if (!isValidPackRootDir(m_activePack.packRoot)) {
                const QString err = QStringLiteral("Verified packRoot (.skillpack-manifest.json + install.sh) not found at %1")
                                        .arg(m_activePack.packRoot);
                appendLog(err);
                setLastError(err);
                setNotice(QStringLiteral("Verified packRoot not found"));
                return;
            }
            const QString canonRoot = QFileInfo(m_activePack.packRoot).canonicalFilePath();
            const QHash<QString, QString> meta = readActiveUpstreamMeta();
            const ManifestPackIdentity mf = readPackManifestIdentity(canonRoot);
            if (!mf.loaded || mf.manifestInvalid) {
                const QString err = mf.error.isEmpty() ? QStringLiteral("Pack manifest unreadable or invalid") : mf.error;
                appendLog(err);
                setLastError(err);
                setNotice(err);
                return;
            }
            const QString mainSkill = !meta.value("skill_name").isEmpty()
                ? meta.value("skill_name")
                : mf.skillName;
            const QString cliName = !meta.value("cli_name").isEmpty()
                ? meta.value("cli_name")
                : mf.cliName;
            const QString metaPackId = !meta.value("pack_id").isEmpty()
                ? meta.value("pack_id")
                : mf.packId;
            if (!isValidSlug(mainSkill) || !isValidSlug(cliName)) {
                const QString err = QStringLiteral("Active pack missing valid skill_name/cli_name in upstream.db or manifest for install.sh verification");
                appendLog(err);
                setLastError(err);
                setNotice(err);
                return;
            }
            if (!metaPackId.isEmpty() && metaPackId != m_activePack.id) {
                const QString err = QStringLiteral("Active pack ID '%1' does not match upstream pack_id '%2'")
                                        .arg(m_activePack.id, metaPackId);
                appendLog(err);
                setLastError(err);
                setNotice(err);
                return;
            }
            const QString cliToVerify = m_activePack.cliPath.isEmpty()
                ? (canonRoot + "/" + mainSkill + "/scripts/" + cliName)
                : m_activePack.cliPath;
            QString cliErr;
            if (!verifyRegisteredCliPath(cliToVerify, m_activePack.packRoot, m_activePack.upstreamDb,
                                         mainSkill, cliName, nullptr, &cliErr, nullptr, m_activePack.id)) {
                appendLog(cliErr);
                setLastError(cliErr);
                setNotice(cliErr);
                return;
            }
            const QString installer = canonRoot + "/install.sh";
            startProcess("Install skill routers", "/bin/bash", {installer}, false, true, false, true);
        }, &regErr)) {
        if (!regErr.isEmpty()) {
            appendLog(regErr);
            setLastError(regErr);
            setNotice(regErr);
        }
    }
}

void Backend::clearLog() {
    m_maintenanceLog.clear();
    emit maintenanceLogChanged();
}

void Backend::copyToClipboard(const QString &text) {
    if (auto *cb = QGuiApplication::clipboard()) {
        cb->setText(text);
        setNotice(QStringLiteral("Copied to clipboard"));
    }
}

void Backend::appendLog(const QString &line) {
    if (line.isEmpty())
        return;
    if (!m_maintenanceLog.isEmpty())
        m_maintenanceLog += '\n';
    m_maintenanceLog += line;
    if (m_maintenanceLog.size() > 32000)
        m_maintenanceLog = m_maintenanceLog.right(28000);
    emit maintenanceLogChanged();
}

void Backend::setNotice(const QString &msg) {
    m_notice = msg;
    emit noticeChanged();
}

void Backend::setLastError(const QString &err) {
    if (m_lastError == err)
        return;
    m_lastError = err;
    emit lastErrorChanged();
}

QString Backend::slugify(const QString &text) const {
    static const QRegularExpression bad(QStringLiteral("[^a-z0-9]+"));
    QString s = text.toLower().replace(bad, "-");
    while (s.startsWith('-'))
        s.remove(0, 1);
    while (s.endsWith('-'))
        s.chop(1);
    return s;
}

QString Backend::utcNow() const {
    return QDateTime::currentDateTimeUtc().toString(Qt::ISODate);
}

QString Backend::renderMarkdown(const QString &source, const QVariantMap &palette) const {
    return renderMarkdownToHtml(source, palette);
}

QString Backend::renderAssetBody(const QString &body, const QString &pathOrTitle, const QVariantMap &palette) const {
    const QString lang = detectLanguageFromFilename(pathOrTitle);
    if (!lang.isEmpty())
        return renderCodeBlockToHtml(body, lang, palette);
    return renderMarkdownToHtml(body, palette);
}

QString Backend::renderDiff(const QString &diffText, const QVariantMap &palette) const {
    return renderCodeBlockToHtml(diffText, QStringLiteral("diff"), palette);
}

void Backend::setAuditError(const QString &err) {
    if (m_auditError == err)
        return;
    m_auditError = err;
    emit auditChanged();
}

QString Backend::resolveSkillpackScriptPath(const QString &fileName, const char *envVar, QString *errOut) const {
    auto verifyCandidate = [&](const QString &rawPath, bool *foundEntryOut) -> QString {
        if (foundEntryOut)
            *foundEntryOut = false;
        const QString trimmed = rawPath.trimmed();
        if (trimmed.isEmpty() || containsNulByte(trimmed)) {
            if (errOut)
                *errOut = QStringLiteral("Invalid empty or NUL-containing script path");
            return {};
        }
        const QString abs = absoluteNormalizedPath(trimmed);
        if (abs.isEmpty() || !abs.startsWith('/')) {
            if (errOut)
                *errOut = QStringLiteral("Script path must be absolute: %1").arg(rawPath);
            return {};
        }
        struct stat st {};
        const QByteArray rawBa = QFile::encodeName(abs);
        if (::lstat(rawBa.constData(), &st) != 0) {
            if (errno != ENOENT && foundEntryOut)
                *foundEntryOut = true;
            if (errOut) {
                *errOut = QStringLiteral("Cannot inspect script %1: %2")
                              .arg(abs, QString::fromLocal8Bit(std::strerror(errno)));
            }
            return {};
        }
        if (foundEntryOut)
            *foundEntryOut = true;
        if (S_ISLNK(st.st_mode)) {
            if (errOut)
                *errOut = QStringLiteral("Refusing symlinked script: %1").arg(abs);
            return {};
        }
        if (!S_ISREG(st.st_mode)) {
            if (errOut)
                *errOut = QStringLiteral("Script is not a regular file: %1").arg(abs);
            return {};
        }
        const uid_t myUid = ::geteuid();
        if (st.st_uid != myUid && st.st_uid != 0) {
            if (errOut)
                *errOut = QStringLiteral("Refusing untrusted owner on script: %1").arg(abs);
            return {};
        }
        if ((st.st_mode & 0022) != 0) {
            if (errOut)
                *errOut = QStringLiteral("Refusing group- or world-writable script: %1").arg(abs);
            return {};
        }
        if (QFileInfo(abs).fileName() != fileName) {
            if (errOut)
                *errOut = QStringLiteral("Refusing unexpected script filename: %1").arg(abs);
            return {};
        }
        if (!validateDirAncestry(QFileInfo(abs).path(), errOut, true))
            return {};
        if (::access(rawBa.constData(), R_OK) != 0) {
            if (errOut)
                *errOut = QStringLiteral("Script is not readable: %1").arg(abs);
            return {};
        }
        return abs;
    };

    if (envVar && qEnvironmentVariableIsSet(envVar)) {
        const QString envPath = qEnvironmentVariable(envVar);
        return verifyCandidate(envPath, nullptr);
    }

    QStringList candidates;
    const QString appDir = QCoreApplication::applicationDirPath();
    if (!appDir.isEmpty()) {
        candidates << (appDir + QStringLiteral("/../../skillpack/") + fileName);
        candidates << (appDir + QStringLiteral("/../skillpack/") + fileName);
        candidates << (appDir + QStringLiteral("/skillpack/") + fileName);
        candidates << (appDir + QStringLiteral("/../share/opinionated/skillpack/") + fileName);
    }
    const QStringList dataHits = QStandardPaths::locateAll(
        QStandardPaths::GenericDataLocation, QStringLiteral("opinionated/skillpack/") + fileName);
    for (const QString &hit : dataHits)
        candidates << hit;
    candidates << (QStringLiteral("/usr/share/opinionated/skillpack/") + fileName);

    QSet<QString> seen;
    for (const QString &cand : candidates) {
        const QString cleaned = QDir::cleanPath(cand);
        if (seen.contains(cleaned))
            continue;
        seen.insert(cleaned);
        bool existsOnDisk = false;
        const QString okPath = verifyCandidate(cleaned, &existsOnDisk);
        if (!okPath.isEmpty())
            return okPath;
        if (existsOnDisk)
            return {};
    }

    if (errOut)
        *errOut = QStringLiteral("Could not locate verified skillpack/%1").arg(fileName);
    return {};
}

QString Backend::resolveAuditScriptPath(QString *errOut) const {
    return resolveSkillpackScriptPath(QStringLiteral("audit.py"), "OPINIONATED_AUDIT_SCRIPT", errOut);
}

bool Backend::observedPackRegistered() const {
    for (const PackRecord &rec : m_packRecords) {
        if (rec.id == QLatin1String("installed-skills"))
            return true;
    }
    return false;
}

QVariantList Backend::userEditablePacks() const {
    QVariantList out;
    const QString droot = defaultDataRoot();
    for (const PackRecord &rec : m_packRecords) {
        if (rec.id.isEmpty() || rec.id == QLatin1String("installed-skills"))
            continue;
        const QString packDir = droot + QStringLiteral("/packs/") + rec.id;
        const QFileInfo pdirFi(packDir);
        const QFileInfo pjFi(packDir + QStringLiteral("/source/pack.json"));
        const QFileInfo rendFi(packDir + QStringLiteral("/rendered"));
        if (!pdirFi.isDir() || pdirFi.isSymLink())
            continue;
        if (!pjFi.exists() || !pjFi.isFile() || pjFi.isSymLink())
            continue;
        if (!rendFi.isDir() || rendFi.isSymLink())
            continue;
        if (!rec.packRootExplicit || rec.packRoot.isEmpty())
            continue;
        const QString expectedRendered = canonicalPathForCompare(rendFi.filePath());
        if (canonicalPathForCompare(rec.packRoot) != expectedRendered)
            continue;
        out << QVariantMap{
            {"id", rec.id},
            {"name", rec.name},
            {"description", rec.description},
            {"upstreamDb", rec.upstreamDb},
            {"localDb", rec.localDb},
            {"packRoot", rec.packRoot},
        };
    }
    return out;
}

void Backend::startAuditProcess(AuditOp op, const QString &action, const QStringList &subArgs,
                                bool passRegistry, const QString &targetPackId,
                                const QString &targetManifest,
                                const QVariantMap &pendingPreviewParams,
                                const QString &scriptName,
                                const char *scriptEnvVar) {
    if (m_auditBusy || m_busy) {
        const QString msg = QStringLiteral("Another backend action is already running");
        setAuditError(msg);
        setNotice(msg);
        return;
    }
    QString scriptErr;
    const QString auditScript = resolveSkillpackScriptPath(scriptName, scriptEnvVar, &scriptErr);
    if (auditScript.isEmpty()) {
        const QString safeErr = formatDisplayText(scriptErr);
        appendLog(safeErr);
        setAuditError(safeErr);
        setLastError(safeErr);
        setNotice(safeErr);
        return;
    }
    const QString pythonBin = QStandardPaths::findExecutable(QStringLiteral("python3"));
    if (pythonBin.isEmpty()) {
        const QString err = QStringLiteral("python3 executable not found in PATH");
        appendLog(err);
        setAuditError(err);
        setLastError(err);
        setNotice(err);
        return;
    }

    QStringList fullArgs;
    fullArgs << QStringLiteral("-I") << auditScript;
    fullArgs << subArgs;
    if (passRegistry)
        fullArgs << QStringLiteral("--registry") << m_registryPath;
    if (!fullArgs.contains(QStringLiteral("--json")))
        fullArgs << QStringLiteral("--json");

    for (const QString &a : fullArgs) {
        if (containsNulByte(a)) {
            const QString err = QStringLiteral("%1 refused: argument contains NUL byte").arg(action);
            setAuditError(err);
            setNotice(err);
            return;
        }
    }

    m_auditBusy = true;
    m_auditBusyAction = action;
    m_auditOp = op;
    m_auditTargetPackId = targetPackId;
    m_auditTargetManifest = targetManifest;
    m_pendingImportPreviewParams = (op == AuditOp::ImportPreview) ? pendingPreviewParams : QVariantMap{};
    m_auditStdout.clear();
    m_auditStdoutTruncated = false;
    m_auditStderr.clear();
    m_auditLocker = std::make_unique<QEventLoopLocker>();
    setAuditError(QString());
    emit auditBusyChanged();

    QProcessEnvironment env = QProcessEnvironment::systemEnvironment();
    stripGitOverrideEnv(env);
    stripPythonOverrideEnv(env);
    const QStringList existingKeys = env.keys();
    for (const QString &k : existingKeys) {
        const QString upper = k.toUpper();
        if (upper.endsWith(QStringLiteral("_UPSTREAM_DB")) || upper.endsWith(QStringLiteral("_LOCAL_DIR")))
            env.remove(k);
    }
    env.insert(QStringLiteral("OPINIONATED_REGISTRY_DB"), m_registryPath);
    m_auditProc.setProcessEnvironment(env);

    QStringList loggedArgs;
    loggedArgs.reserve(subArgs.size());
    for (const QString &arg : subArgs)
        loggedArgs << formatDisplayPath(arg);
    appendLog(QStringLiteral("$ python3 -I %1 %2").arg(scriptName, loggedArgs.join(' ')));
    m_auditTimeout.start();
    m_auditProc.start(pythonBin, fullArgs);
}

void Backend::handleAuditProcessFinished(AuditOp op, const QString &action, int code, QProcess::ExitStatus status,
                                         const QByteArray &stdoutData, bool stdoutTruncated,
                                         const QByteArray &stderrData, const QString &targetPackId,
                                         const QString &targetManifest, const QVariantMap &previewParams) {
    const QString errText = formatDisplayText(QString::fromUtf8(stderrData).trimmed());
    const bool ok = (status == QProcess::NormalExit && code == 0);
    if (!ok) {
        const QString detail = errText.isEmpty()
            ? QStringLiteral("%1 failed (exit %2)").arg(action).arg(code)
            : errText;
        appendLog(detail);
        setAuditError(detail);
        setLastError(detail);
        setNotice(QStringLiteral("%1 failed").arg(action));
        return;
    }
    if (stdoutTruncated) {
        const QString err = QStringLiteral("%1 JSON output exceeded %2 bytes limit").arg(action).arg(kMaxAuditStdoutBytes);
        appendLog(err);
        setAuditError(err);
        setLastError(err);
        setNotice(QStringLiteral("%1 output truncated").arg(action));
        return;
    }
    QJsonParseError jerr;
    const QJsonDocument doc = QJsonDocument::fromJson(stdoutData, &jerr);
    if (jerr.error != QJsonParseError::NoError || !doc.isObject()) {
        const QString err = QStringLiteral("%1 returned invalid JSON: %2").arg(action, jerr.errorString());
        appendLog(err);
        setAuditError(err);
        setLastError(err);
        setNotice(QStringLiteral("%1 returned invalid JSON").arg(action));
        return;
    }

    const QVariantMap payload = doc.object().toVariantMap();
    setAuditError(QString());
    setLastError(QString());

    switch (op) {
    case AuditOp::Audit: {
        m_auditReport = payload;
        emit auditChanged();
        const QVariantMap summary = payload.value(QStringLiteral("summary")).toMap();
        setNotice(QStringLiteral("Skill audit: %1 skills (~%2 active fm tok)")
                      .arg(summary.value(QStringLiteral("unique_skills")).toInt())
                      .arg(summary.value(QStringLiteral("active_session_frontmatter_tokens")).toInt()));
        if (observedPackRegistered())
            runDiffObserved();
        break;
    }
    case AuditOp::SyncObserved: {
        loadPacksFromRegistry();
        if (m_activePackId == QLatin1String("installed-skills")) {
            if (m_editorDirty) {
                m_pendingActivePackReload = true;
                computeStatus();
            } else {
                refreshAll();
            }
        }
        setNotice(QStringLiteral("Observed mirror synced (%1 skills)")
                      .arg(payload.value(QStringLiteral("skill_count")).toInt()));
        runDiffObserved();
        break;
    }
    case AuditOp::DiffObserved: {
        m_observedDiff = payload;
        emit observedDiffChanged();
        const int modCount = payload.value(QStringLiteral("modified")).toList().size();
        const int addCount = payload.value(QStringLiteral("added")).toList().size();
        const int remCount = payload.value(QStringLiteral("removed")).toList().size();
        const int revCount = payload.value(QStringLiteral("override_review_needed_count")).toInt();
        setNotice(QStringLiteral("Observed diff: %1 added, %2 modified, %3 removed (%4 override reviews)")
                      .arg(addCount).arg(modCount).arg(remCount).arg(revCount));
        break;
    }
    case AuditOp::InitPack: {
        loadPacksFromRegistry();
        const QString newId = payload.value(QStringLiteral("pack_id")).toString();
        if (!newId.isEmpty() && !m_editorDirty)
            selectPack(newId);
        setNotice(QStringLiteral("Created custom pack '%1'").arg(newId));
        break;
    }
    case AuditOp::ImportPreview: {
        QVariantMap stamped = payload;
        for (auto it = previewParams.constBegin(); it != previewParams.constEnd(); ++it)
            stamped.insert(it.key(), it.value());
        m_importPreview = stamped;
        emit importPreviewChanged();
        const QString scoutStatus = stamped.value(QStringLiteral("scout")).toMap().value(QStringLiteral("status")).toString();
        setNotice(QStringLiteral("Import preview ready (%1 files, scout=%2)")
                      .arg(stamped.value(QStringLiteral("file_count")).toInt())
                      .arg(scoutStatus));
        break;
    }
    case AuditOp::ImportApply: {
        if (!m_importPreview.isEmpty()) {
            m_importPreview.clear();
            emit importPreviewChanged();
        }
        loadPacksFromRegistry();
        if (!targetPackId.isEmpty() && m_activePackId == targetPackId) {
            if (m_editorDirty) {
                m_pendingActivePackReload = true;
                computeStatus();
            } else {
                refreshAll();
            }
        }
        const QString tSlug = payload.value(QStringLiteral("target_slug")).toString();
        setNotice(QStringLiteral("Imported skill '%1' into %2").arg(tSlug, targetPackId));
        runSkillAudit();
        break;
    }
    case AuditOp::PlanCleanup: {
        m_cleanupPlan = payload;
        emit cleanupPlanChanged();
        setNotice(QStringLiteral("Cleanup plan: %1 displaceable entries (~%2 fm tok saved)")
                      .arg(payload.value(QStringLiteral("displaceable")).toList().size())
                      .arg(payload.value(QStringLiteral("saved_frontmatter_tokens")).toInt()));
        break;
    }
    case AuditOp::ApplyCleanup: {
        m_cleanupPlan = payload;
        m_lastCleanupManifest = payload.value(QStringLiteral("manifest_path")).toString();
        emit cleanupPlanChanged();
        setNotice(QStringLiteral("Displaced %1 skill entries (~%2 fm tok saved)")
                      .arg(payload.value(QStringLiteral("displaced_count")).toInt())
                      .arg(payload.value(QStringLiteral("saved_frontmatter_tokens")).toInt()));
        runSkillAudit();
        break;
    }
    case AuditOp::RestoreCleanup: {
        if (!targetManifest.isEmpty() && m_lastCleanupManifest == targetManifest)
            m_lastCleanupManifest.clear();
        m_cleanupPlan.clear();
        emit cleanupPlanChanged();
        setNotice(QStringLiteral("Restored %1 skill entries")
                      .arg(payload.value(QStringLiteral("restored_count")).toInt()));
        runSkillAudit();
        break;
    }
    case AuditOp::MemoryAudit: {
        m_memoryReport = payload;
        emit memoryChanged();
        const QVariantMap summary = payload.value(QStringLiteral("summary")).toMap();
        setNotice(QStringLiteral("Memory audit: %1 entries (~%2 tok, %3 high lint)")
                      .arg(summary.value(QStringLiteral("total_entries")).toInt())
                      .arg(summary.value(QStringLiteral("total_tokens")).toInt())
                      .arg(summary.value(QStringLiteral("lint_high_entries")).toInt()));
        break;
    }
    case AuditOp::MemoryPurgePlan: {
        m_memoryPurgePlan = payload;
        emit memoryPurgePlanChanged();
        setNotice(QStringLiteral("Purge preview: %1 file(s) (%2 B)")
                      .arg(payload.value(QStringLiteral("items")).toList().size())
                      .arg(payload.value(QStringLiteral("total_bytes")).toInt()));
        break;
    }
    case AuditOp::MemoryPurgeApply: {
        m_memoryPurgePlan = payload;
        m_lastMemoryPurgeManifest = payload.value(QStringLiteral("manifest_path")).toString();
        emit memoryPurgePlanChanged();
        setNotice(QStringLiteral("Purged %1 memory file(s)")
                      .arg(payload.value(QStringLiteral("purged_count")).toInt()));
        runMemoryAudit();
        break;
    }
    case AuditOp::MemoryPurgeRestore: {
        if (!targetManifest.isEmpty() && m_lastMemoryPurgeManifest == targetManifest)
            m_lastMemoryPurgeManifest.clear();
        m_memoryPurgePlan.clear();
        emit memoryPurgePlanChanged();
        setNotice(QStringLiteral("Restored %1 memory file(s)")
                      .arg(payload.value(QStringLiteral("restored_count")).toInt()));
        runMemoryAudit();
        break;
    }
    case AuditOp::MemoryPromote: {
        loadPacksFromRegistry();
        if (!targetPackId.isEmpty() && m_activePackId == targetPackId && !m_editorDirty)
            reloadLocalList();
        setNotice(QStringLiteral("Promoted memory to %1:%2")
                      .arg(payload.value(QStringLiteral("pack_id")).toString(),
                           payload.value(QStringLiteral("local_id")).toString()));
        break;
    }
    case AuditOp::MemoryExport: {
        const QString md = payload.value(QStringLiteral("markdown")).toString();
        copyToClipboard(md);
        const int red = payload.value(QStringLiteral("redacted_entries")).toInt();
        setNotice(red > 0
                      ? QStringLiteral("Copied memory Markdown (%1 high-severity entry redacted)").arg(red)
                      : QStringLiteral("Copied memory Markdown to clipboard"));
        break;
    }
    case AuditOp::None:
        break;
    }
}

void Backend::runMemoryAudit() {
    startAuditProcess(AuditOp::MemoryAudit, QStringLiteral("Memory audit"),
                      {QStringLiteral("audit"), QStringLiteral("--json")},
                      false, {}, {}, {},
                      QStringLiteral("memory_audit.py"), "OPINIONATED_MEMORY_SCRIPT");
}

void Backend::clearMemoryPurgePlan() {
    if (m_memoryPurgePlan.isEmpty())
        return;
    m_memoryPurgePlan.clear();
    emit memoryPurgePlanChanged();
}

void Backend::runPlanMemoryPurge(const QStringList &paths) {
    QStringList clean;
    for (const QString &p : paths) {
        const QString t = p.trimmed();
        if (!t.isEmpty() && !containsNulByte(t) && QFileInfo(t).isAbsolute() && !t.startsWith(QLatin1Char('-')))
            clean << t;
    }
    if (clean.isEmpty()) {
        const QString err = QStringLiteral("Select at least one Markdown memory file to purge");
        setAuditError(err);
        setNotice(err);
        return;
    }
    clean.sort();
    clean.removeDuplicates();
    QStringList args{QStringLiteral("purge")};
    args << QStringLiteral("--json") << QStringLiteral("--");
    args << clean;
    startAuditProcess(AuditOp::MemoryPurgePlan, QStringLiteral("Preview memory purge"),
                      args, false, {}, {}, {},
                      QStringLiteral("memory_audit.py"), "OPINIONATED_MEMORY_SCRIPT");
}

void Backend::runApplyMemoryPurge(const QStringList &paths) {
    QStringList clean;
    for (const QString &p : paths) {
        const QString t = p.trimmed();
        if (!t.isEmpty() && !containsNulByte(t) && QFileInfo(t).isAbsolute() && !t.startsWith(QLatin1Char('-')))
            clean << t;
    }
    clean.sort();
    clean.removeDuplicates();

    QStringList planned;
    for (const QVariant &v : m_memoryPurgePlan.value(QStringLiteral("items")).toList())
        planned << v.toMap().value(QStringLiteral("entry_path")).toString();
    planned.sort();
    planned.removeDuplicates();

    const QString planSha = m_memoryPurgePlan.value(QStringLiteral("plan_sha256")).toString().trimmed().toLower();
    static const QRegularExpression shaRe(QStringLiteral("\\A[0-9a-f]{64}\\z"));
    const bool valid = !clean.isEmpty()
        && !m_memoryPurgePlan.isEmpty()
        && !m_memoryPurgePlan.value(QStringLiteral("apply")).toBool()
        && clean == planned
        && shaRe.match(planSha).hasMatch();
    if (!valid) {
        const QString err = QStringLiteral("Memory purge preview is missing or stale for the selected files; run Preview Purge first");
        setAuditError(err);
        setNotice(err);
        return;
    }
    QStringList args{
        QStringLiteral("purge"),
        QStringLiteral("--apply"),
        QStringLiteral("--expected-plan-sha256"), planSha,
        QStringLiteral("--json"),
        QStringLiteral("--"),
    };
    args << clean;
    startAuditProcess(AuditOp::MemoryPurgeApply, QStringLiteral("Apply memory purge"),
                      args, false, {}, {}, {},
                      QStringLiteral("memory_audit.py"), "OPINIONATED_MEMORY_SCRIPT");
}

void Backend::runRestoreMemoryPurge(const QString &manifestPath, bool force) {
    const QString mp = manifestPath.trimmed();
    if (mp.isEmpty() || containsNulByte(mp) || !QFileInfo(mp).isAbsolute() || mp.startsWith(QLatin1Char('-'))) {
        const QString err = QStringLiteral("Invalid memory purge manifest path: %1").arg(formatDisplayPath(manifestPath));
        setAuditError(err);
        setNotice(err);
        return;
    }
    struct stat st {};
    if (::lstat(QFile::encodeName(mp).constData(), &st) != 0 || S_ISLNK(st.st_mode) || !S_ISREG(st.st_mode)
        || st.st_uid != ::geteuid()) {
        const QString err = QStringLiteral("Refusing missing, symlinked, or untrusted purge manifest: %1")
                                .arg(formatDisplayPath(mp));
        setAuditError(err);
        setNotice(err);
        return;
    }
    QStringList args{QStringLiteral("restore"), mp};
    if (force)
        args << QStringLiteral("--force");
    args << QStringLiteral("--json");
    startAuditProcess(AuditOp::MemoryPurgeRestore, QStringLiteral("Restore purged memories"),
                      args, false, {}, mp, {},
                      QStringLiteral("memory_audit.py"), "OPINIONATED_MEMORY_SCRIPT");
}

void Backend::runPromoteMemory(const QString &entryId, const QString &packId,
                               const QString &kind, bool allowSensitive, bool apply) {
    const QString eid = entryId.trimmed();
    const QString pid = packId.trimmed();
    const QString k = kind.trimmed().isEmpty() ? QStringLiteral("logbook") : kind.trimmed();
    if (eid.isEmpty() || containsNulByte(eid) || eid.startsWith(QLatin1Char('-'))) {
        const QString err = QStringLiteral("Invalid memory entry ID");
        setAuditError(err);
        setNotice(err);
        return;
    }
    if (!isValidPackId(pid)) {
        const QString err = QStringLiteral("Invalid target pack ID '%1'").arg(packId);
        setAuditError(err);
        setNotice(err);
        return;
    }
    static const QStringList validKinds{
        QStringLiteral("override"), QStringLiteral("device"), QStringLiteral("env"), QStringLiteral("logbook")
    };
    if (!validKinds.contains(k)) {
        const QString err = QStringLiteral("Invalid local entry kind '%1'").arg(kind);
        setAuditError(err);
        setNotice(err);
        return;
    }
    QStringList args{
        QStringLiteral("promote"), eid,
        QStringLiteral("--pack"), pid,
        QStringLiteral("--kind"), k,
    };
    if (allowSensitive)
        args << QStringLiteral("--allow-sensitive");
    if (apply)
        args << QStringLiteral("--apply");
    args << QStringLiteral("--json");
    startAuditProcess(AuditOp::MemoryPromote, QStringLiteral("Promote memory"),
                      args, true, pid, {}, {},
                      QStringLiteral("memory_audit.py"), "OPINIONATED_MEMORY_SCRIPT");
}

void Backend::exportMemoryToClipboard(const QString &entryId) {
    const QString eid = entryId.trimmed();
    if (eid.isEmpty() || containsNulByte(eid) || eid.startsWith(QLatin1Char('-'))) {
        const QString err = QStringLiteral("Invalid memory entry ID");
        setAuditError(err);
        setNotice(err);
        return;
    }
    QStringList args{QStringLiteral("export"), eid, QStringLiteral("--json")};
    startAuditProcess(AuditOp::MemoryExport, QStringLiteral("Export memory"),
                      args, false, {}, {}, {},
                      QStringLiteral("memory_audit.py"), "OPINIONATED_MEMORY_SCRIPT");
}

void Backend::runSkillAudit() {
    startAuditProcess(AuditOp::Audit, QStringLiteral("Skill audit"), {QStringLiteral("audit"), QStringLiteral("--json")});
}

void Backend::runSyncObserved() {
    startAuditProcess(AuditOp::SyncObserved, QStringLiteral("Sync observed mirror"),
                      {QStringLiteral("sync-observed"), QStringLiteral("--apply"), QStringLiteral("--json")});
}

void Backend::runDiffObserved() {
    startAuditProcess(AuditOp::DiffObserved, QStringLiteral("Check observed drift"),
                      {QStringLiteral("diff-observed"), QStringLiteral("--json")});
}

void Backend::runInitUserPack(const QString &packId, const QString &name, const QString &description) {
    if (m_auditBusy || m_busy) {
        const QString msg = QStringLiteral("Another backend action is already running");
        setAuditError(msg);
        setNotice(msg);
        return;
    }
    const QString pid = packId.trimmed();
    if (!isValidPackId(pid) || pid == QLatin1String("installed-skills")) {
        const QString err = QStringLiteral("Invalid pack ID '%1' (use lowercase alphanumeric slug, not 'installed-skills')").arg(packId);
        setAuditError(err);
        setNotice(err);
        return;
    }
    loadPacksFromRegistry();
    for (const PackRecord &rec : m_packRecords) {
        if (rec.id == pid) {
            const QString err = QStringLiteral("Pack ID '%1' is already registered").arg(pid);
            setAuditError(err);
            setNotice(err);
            return;
        }
    }
    if (containsNulByte(name) || containsNulByte(description)) {
        const QString err = QStringLiteral("Pack name or description contains invalid NUL byte");
        setAuditError(err);
        setNotice(err);
        return;
    }
    QStringList args{QStringLiteral("pack-init"), pid};
    const QString cleanName = name.trimmed();
    const QString cleanDesc = description.trimmed();
    if (!cleanName.isEmpty())
        args << QStringLiteral("--name") << cleanName;
    if (!cleanDesc.isEmpty())
        args << QStringLiteral("--description") << cleanDesc;
    args << QStringLiteral("--json");
    startAuditProcess(AuditOp::InitPack, QStringLiteral("Initialize pack"), args, true, pid);
}

void Backend::runImportSkill(const QString &skillPath, const QString &packId, const QString &slug,
                             bool includeOsStock, bool apply, bool allowScoutFindings, bool skipScout) {
    const QString sp = skillPath.trimmed();
    const QString pid = packId.trimmed();
    const QString cleanSlug = slug.trimmed();
    if (sp.isEmpty() || containsNulByte(sp) || !QFileInfo(sp).isAbsolute() || sp.startsWith(QLatin1Char('-'))) {
        const QString err = QStringLiteral("Invalid skill path for import: %1").arg(formatDisplayPath(skillPath));
        setAuditError(err);
        setNotice(err);
        return;
    }
    if (!isValidPackId(pid) || pid == QLatin1String("installed-skills")) {
        const QString err = QStringLiteral("Invalid target user pack '%1'").arg(packId);
        setAuditError(err);
        setNotice(err);
        return;
    }
    bool pidEditable = false;
    for (const QVariant &v : userEditablePacks()) {
        if (v.toMap().value(QStringLiteral("id")).toString() == pid) {
            pidEditable = true;
            break;
        }
    }
    if (!pidEditable) {
        const QString err = QStringLiteral("Target user pack '%1' is missing, unregistered, or not editable").arg(pid);
        setAuditError(err);
        setNotice(err);
        return;
    }
    if (!cleanSlug.isEmpty() && !isValidSlug(cleanSlug)) {
        const QString err = QStringLiteral("Invalid target slug '%1'").arg(slug);
        setAuditError(err);
        setNotice(err);
        return;
    }

    QVariantMap pendingPreview;
    QString sourceSha;
    if (apply) {
        sourceSha = m_importPreview.value(QStringLiteral("source_sha256")).toString().trimmed().toLower();
        static const QRegularExpression shaRe(QStringLiteral("\\A[0-9a-f]{64}\\z"));
        const bool previewValid = !m_importPreview.isEmpty()
            && m_importPreview.value(QStringLiteral("requested_skill_path")).toString() == sp
            && m_importPreview.value(QStringLiteral("requested_pack_id")).toString() == pid
            && m_importPreview.value(QStringLiteral("requested_slug")).toString() == cleanSlug
            && m_importPreview.value(QStringLiteral("requested_include_os_stock")).toBool() == includeOsStock
            && m_importPreview.value(QStringLiteral("requested_allow_scout_findings")).toBool() == allowScoutFindings
            && m_importPreview.value(QStringLiteral("requested_skip_scout")).toBool() == skipScout
            && shaRe.match(sourceSha).hasMatch();
        if (!previewValid) {
            const QString err = QStringLiteral("Import preview is missing or stale for the current settings; run Preview first");
            setAuditError(err);
            setNotice(err);
            return;
        }
    } else {
        pendingPreview = QVariantMap{
            {QStringLiteral("requested_skill_path"), sp},
            {QStringLiteral("requested_pack_id"), pid},
            {QStringLiteral("requested_slug"), cleanSlug},
            {QStringLiteral("requested_include_os_stock"), includeOsStock},
            {QStringLiteral("requested_allow_scout_findings"), allowScoutFindings},
            {QStringLiteral("requested_skip_scout"), skipScout},
        };
    }

    QStringList args{QStringLiteral("import-skill"), sp, QStringLiteral("--pack"), pid};
    if (!cleanSlug.isEmpty())
        args << QStringLiteral("--slug") << cleanSlug;
    if (includeOsStock)
        args << QStringLiteral("--include-os-stock");
    if (skipScout)
        args << QStringLiteral("--skip-scout");
    if (allowScoutFindings)
        args << QStringLiteral("--allow-scout-findings");
    if (apply) {
        args << QStringLiteral("--expected-source-sha256") << sourceSha;
        args << QStringLiteral("--apply");
    }
    args << QStringLiteral("--json");

    startAuditProcess(apply ? AuditOp::ImportApply : AuditOp::ImportPreview,
                      apply ? QStringLiteral("Import skill") : QStringLiteral("Preview skill import"),
                      args, true, pid, {}, pendingPreview);
}

void Backend::clearImportPreview() {
    if (m_importPreview.isEmpty())
        return;
    m_importPreview.clear();
    emit importPreviewChanged();
}

void Backend::clearCleanupPlan() {
    if (m_cleanupPlan.isEmpty())
        return;
    m_cleanupPlan.clear();
    emit cleanupPlanChanged();
}

QString Backend::formatDisplayPath(const QString &path) const {
    const QString home = QDir::homePath();
    if (home.isEmpty())
        return path;
    if (path == home)
        return QStringLiteral("~");
    const QString prefix = home.endsWith('/') ? home : (home + QLatin1Char('/'));
    if (path.startsWith(prefix))
        return QStringLiteral("~/") + path.mid(prefix.size());
    return path;
}

QString Backend::formatDisplayText(const QString &text) const {
    const QString homeDir = QDir::homePath();
    if (homeDir.isEmpty() || homeDir.size() <= 1 || text.isEmpty())
        return text;
    const QString cleanHome = homeDir.endsWith(QLatin1Char('/')) ? homeDir.chopped(1) : homeDir;
    const QRegularExpression homeRe(QRegularExpression::escape(cleanHome) + QStringLiteral("(?=/|$|[\\s'\"\\):,\\];])"));
    QString out = text;
    out.replace(homeRe, QStringLiteral("~"));
    return out;
}

void Backend::runPlanCleanup(const QString &packId, bool includeOsStock, const QString &mode) {
    const QString pid = packId.trimmed();
    const QString cleanMode = mode.trimmed().isEmpty() ? QStringLiteral("displace") : mode.trimmed();
    if (!pid.isEmpty() && (!isValidPackId(pid) || pid == QLatin1String("installed-skills"))) {
        const QString err = QStringLiteral("Invalid cleanup pack filter '%1'").arg(packId);
        setAuditError(err);
        setNotice(err);
        return;
    }
    if (cleanMode != QLatin1String("displace") && cleanMode != QLatin1String("stub")) {
        const QString err = QStringLiteral("Invalid cleanup mode '%1' (expected 'displace' or 'stub')").arg(mode);
        setAuditError(err);
        setNotice(err);
        return;
    }
    QStringList args{QStringLiteral("cleanup")};
    if (!pid.isEmpty())
        args << QStringLiteral("--pack") << pid;
    if (includeOsStock)
        args << QStringLiteral("--include-os-stock");
    if (cleanMode == QLatin1String("stub"))
        args << QStringLiteral("--mode") << QStringLiteral("stub");
    args << QStringLiteral("--json");
    startAuditProcess(AuditOp::PlanCleanup, QStringLiteral("Plan skill cleanup"), args, true, pid);
}

void Backend::runApplyCleanup(const QString &packId, bool includeOsStock, const QString &mode) {
    const QString pid = packId.trimmed();
    const QString cleanMode = mode.trimmed().isEmpty() ? QStringLiteral("displace") : mode.trimmed();
    if (!pid.isEmpty() && (!isValidPackId(pid) || pid == QLatin1String("installed-skills"))) {
        const QString err = QStringLiteral("Invalid cleanup pack filter '%1'").arg(packId);
        setAuditError(err);
        setNotice(err);
        return;
    }
    if (cleanMode != QLatin1String("displace") && cleanMode != QLatin1String("stub")) {
        const QString err = QStringLiteral("Invalid cleanup mode '%1' (expected 'displace' or 'stub')").arg(mode);
        setAuditError(err);
        setNotice(err);
        return;
    }
    const QString expectedScope = pid.isEmpty() ? QStringLiteral("*") : pid;
    const QString planMode = m_cleanupPlan.value(QStringLiteral("mode")).toString().trimmed().isEmpty()
        ? QStringLiteral("displace")
        : m_cleanupPlan.value(QStringLiteral("mode")).toString().trimmed();
    const QString planSha = m_cleanupPlan.value(QStringLiteral("plan_sha256")).toString().trimmed().toLower();
    static const QRegularExpression shaRe(QStringLiteral("\\A[0-9a-f]{64}\\z"));
    const bool planMatches = !m_cleanupPlan.isEmpty()
        && !m_cleanupPlan.value(QStringLiteral("apply")).toBool()
        && m_cleanupPlan.value(QStringLiteral("pack_id")).toString() == expectedScope
        && m_cleanupPlan.value(QStringLiteral("include_os_stock")).toBool() == includeOsStock
        && planMode == cleanMode
        && shaRe.match(planSha).hasMatch();
    if (!planMatches) {
        const QString err = QStringLiteral("Cleanup preview is missing, stale, or already applied for this scope; run Preview Cleanup first");
        setAuditError(err);
        setNotice(err);
        return;
    }
    QStringList args{QStringLiteral("cleanup")};
    if (!pid.isEmpty())
        args << QStringLiteral("--pack") << pid;
    if (includeOsStock)
        args << QStringLiteral("--include-os-stock");
    if (cleanMode == QLatin1String("stub"))
        args << QStringLiteral("--mode") << QStringLiteral("stub");
    args << QStringLiteral("--expected-plan-sha256") << planSha;
    args << QStringLiteral("--apply") << QStringLiteral("--json");
    startAuditProcess(AuditOp::ApplyCleanup, QStringLiteral("Apply skill cleanup"), args, true, pid);
}

void Backend::runRestoreCleanup(const QString &manifestPath, bool force) {
    const QString mp = manifestPath.trimmed();
    if (mp.isEmpty() || containsNulByte(mp) || !QFileInfo(mp).isAbsolute() || mp.startsWith(QLatin1Char('-'))) {
        const QString err = QStringLiteral("Invalid cleanup manifest path: %1").arg(formatDisplayPath(manifestPath));
        setAuditError(err);
        setNotice(err);
        return;
    }
    struct stat st {};
    if (::lstat(QFile::encodeName(mp).constData(), &st) != 0 || S_ISLNK(st.st_mode) || !S_ISREG(st.st_mode)
        || st.st_uid != ::geteuid()) {
        const QString err = QStringLiteral("Refusing missing, symlinked, or untrusted cleanup manifest: %1")
                                .arg(formatDisplayPath(mp));
        setAuditError(err);
        setNotice(err);
        return;
    }
    QStringList args{QStringLiteral("restore"), mp};
    if (force)
        args << QStringLiteral("--force");
    args << QStringLiteral("--json");
    startAuditProcess(AuditOp::RestoreCleanup, QStringLiteral("Restore cleaned skills"), args, false, {}, mp);
}

QString Backend::resolveObservedSlugForKey(const QString &slugOrCanonicalKey) const {
    const QString clean = slugOrCanonicalKey.trimmed();
    if (clean.isEmpty())
        return {};
    if (!clean.contains(':') && !clean.startsWith('/'))
        return clean;
    if (clean.startsWith(QStringLiteral("skill:")))
        return clean.mid(6);

    if (m_activePack.id != QLatin1String("installed-skills") || m_activePack.upstreamDb.isEmpty())
        return {};
    const QString manifestPath = QFileInfo(m_activePack.upstreamDb).path() + QStringLiteral("/snapshot-manifest.json");
    struct stat st {};
    const QByteArray rawBa = QFile::encodeName(manifestPath);
    if (::lstat(rawBa.constData(), &st) != 0 || S_ISLNK(st.st_mode) || !S_ISREG(st.st_mode)
        || (st.st_uid != ::geteuid() && st.st_uid != 0) || st.st_size > 128LL * 1024 * 1024) {
        return {};
    }
    QFile f(manifestPath);
    if (!f.open(QIODevice::ReadOnly))
        return {};
    const QJsonDocument doc = QJsonDocument::fromJson(f.readAll());
    if (!doc.isObject())
        return {};
    const QJsonArray skills = doc.object().value(QStringLiteral("skills")).toArray();
    for (const QJsonValue &sv : skills) {
        const QJsonObject obj = sv.toObject();
        if (obj.value(QStringLiteral("canonical_key")).toString() == clean
            || obj.value(QStringLiteral("resolved_dir")).toString() == clean) {
            return obj.value(QStringLiteral("slug")).toString();
        }
    }
    return {};
}

bool Backend::openObservedSkill(const QString &slugOrCanonicalKey) {
    if (m_editorDirty) {
        setNotice(QStringLiteral("Save or discard local edits before switching to observed skills"));
        return false;
    }
    if (!observedPackRegistered()) {
        setNotice(QStringLiteral("Observed skills pack is not registered; run Sync Observed Mirror first"));
        return false;
    }
    if (m_activePackId != QLatin1String("installed-skills")) {
        if (!selectPack(QStringLiteral("installed-skills")))
            return false;
    }
    if (!m_upstreamHealthy || !m_hasSkills)
        return false;

    const QString key = slugOrCanonicalKey.trimmed();
    if (key.isEmpty()) {
        setUpstreamSection(QStringLiteral("skills"));
        setUpstreamSearch(QString());
        setUpstreamSkillSource(QString());
        setUpstreamSkillDocFilter(QString());
        return true;
    }
    const QString resolved = resolveObservedSlugForKey(key);
    if (resolved.isEmpty()) {
        setNotice(QStringLiteral("Observed skill '%1' not found in snapshot; try Sync Observed Mirror").arg(key));
        return false;
    }
    if (openUpstreamBySlug(QStringLiteral("skill:") + resolved))
        return true;
    setNotice(QStringLiteral("Observed skill '%1' not found in upstream.db; try Sync Observed Mirror").arg(resolved));
    return false;
}

bool Backend::openObservedOverride(const QString &overrideId) {
    const QString oid = overrideId.trimmed();
    if (oid.isEmpty())
        return false;
    if (m_editorDirty) {
        setNotice(QStringLiteral("Save or discard local edits before opening override"));
        return false;
    }
    if (!observedPackRegistered()) {
        setNotice(QStringLiteral("Observed skills pack is not registered"));
        return false;
    }
    if (m_activePackId != QLatin1String("installed-skills")) {
        if (!selectPack(QStringLiteral("installed-skills")))
            return false;
    }
    setLocalKindFilter(QStringLiteral("all"));
    setLocalSearch(QString());
    bool exists = false;
    for (const QVariant &itemVar : m_localItems) {
        if (itemVar.toMap().value(QStringLiteral("id")).toString() == oid) {
            exists = true;
            break;
        }
    }
    if (!exists) {
        setNotice(QStringLiteral("Local override '%1' not found in installed-skills local.db").arg(oid));
        return false;
    }
    selectLocal(oid);
    return m_selectedLocalId == oid;
}
