#pragma once

#include <QString>
#include <QVariantMap>

QString renderMarkdownToHtml(const QString &source, const QVariantMap &palette);
QString renderCodeBlockToHtml(const QString &code, const QString &language, const QVariantMap &palette);
QString detectLanguageFromFilename(const QString &filenameOrSlug);
