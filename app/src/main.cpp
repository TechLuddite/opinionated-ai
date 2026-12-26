// Opinionated: human interface for Opinionated dual-DB knowledge packs.

#include <QCommandLineOption>
#include <QCommandLineParser>
#include <QGuiApplication>
#include <QIcon>
#include <QKeySequence>
#include <QQmlApplicationEngine>
#include <QQmlContext>
#include <QQuickStyle>
#include <QQuickWindow>
#include <QTimer>
#include <QUrl>

#include <cstdio>

#include "backend.h"
#include "theme.h"
#include "translator.h"

int main(int argc, char *argv[]) {
    QGuiApplication app(argc, argv);
    app.setApplicationName("opinionated");
    app.setApplicationVersion("0.1.0");

    app.setDesktopFileName("opinionated");
    app.setWindowIcon(QIcon::fromTheme("opinionated", QIcon(":/opinionated.svg")));

    QCommandLineParser parser;
    parser.setApplicationDescription("Opinionated AI dual-DB knowledge browser and manager");
    parser.addHelpOption();
    parser.addVersionOption();
    QCommandLineOption packOpt(QStringList{"p", "pack"}, "Select a registered pack by id on startup.", "id");
    QCommandLineOption tabOpt(QStringList{"t", "tab"}, "Start on tab: upstream, local, maintenance, audit, drift, or memory.", "name");
    parser.addOption(packOpt);
    parser.addOption(tabOpt);
    parser.process(app);

    QQuickStyle::setStyle("Material");

    Translator translator;
    app.installTranslator(&translator);

    Theme theme;
    const bool hasPackOpt = parser.isSet(packOpt);
    const QString requestedPack = hasPackOpt ? parser.value(packOpt) : QString();
    if (hasPackOpt && requestedPack.trimmed().isEmpty()) {
        std::fprintf(stderr, "Requested pack '' is not registered\n");
        return 1;
    }
    Backend backend({}, nullptr, true, requestedPack);
    if (hasPackOpt && backend.activePackId() != requestedPack) {
        const QString err = backend.lastError().isEmpty()
            ? QStringLiteral("Requested pack '%1' is not registered").arg(requestedPack)
            : backend.lastError();
        std::fprintf(stderr, "%s\n", qPrintable(err));
        return 1;
    }

    QQmlApplicationEngine engine;
    QObject::connect(&translator, &Translator::changed, &engine, &QQmlEngine::retranslate);
    engine.rootContext()->setContextProperty("translator", &translator);
    engine.rootContext()->setContextProperty("theme", &theme);
    engine.rootContext()->setContextProperty("backend", &backend);
    engine.rootContext()->setContextProperty("initialTab", parser.value(tabOpt));
    engine.load(QUrl("qrc:/Main.qml"));
    if (engine.rootObjects().isEmpty())
        return 1;

    if (const QString shot = qEnvironmentVariable("OMARCHY_LOOK_SCREENSHOT"); !shot.isEmpty()) {
        const QStringList size = qEnvironmentVariable("OMARCHY_LOOK_SIZE").split('x');
        if (auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst()); window && size.size() == 2)
            window->resize(size[0].toInt(), size[1].toInt());
        const QStringList keys = qEnvironmentVariable("OMARCHY_LOOK_KEYS").split(' ', Qt::SkipEmptyParts);
        for (int i = 0; i < keys.size(); ++i) {
            QTimer::singleShot(800 + i * 300, &app, [&engine, key = QKeySequence(keys[i])] {
                for (QObject *shortcut : engine.rootObjects().constFirst()->findChildren<QObject *>()) {
                    if (qstrcmp(shortcut->metaObject()->className(), "QQuickShortcut") == 0
                        && shortcut->property("enabled").toBool()
                        && QKeySequence(shortcut->property("sequence").toString()) == key) {
                        QMetaObject::invokeMethod(shortcut, "activated");
                        break;
                    }
                }
            });
        }
        const int delay = qEnvironmentVariableIsSet("OMARCHY_LOOK_DELAY_MS") ? qEnvironmentVariableIntValue("OMARCHY_LOOK_DELAY_MS") : 1500;
        QTimer::singleShot(800 + keys.size() * 300 + delay, &app, [&engine, shot] {
            if (auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst()))
                window->grabWindow().save(shot);
            QCoreApplication::quit();
        });
    }

    return app.exec();
}
