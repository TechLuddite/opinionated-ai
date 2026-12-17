#include "markdown.h"

#include <QColor>
#include <QFileInfo>
#include <QHash>
#include <QJsonDocument>
#include <QObject>
#include <QSet>
#include <QStringList>
#include <QVector>
#include <algorithm>
#include <cmath>

namespace {

constexpr int kMaxMarkdownChars = 524288;
constexpr int kMaxTableColumns = 64;
constexpr int kMaxTableCells = 4096;
constexpr int kMaxHtmlOutputChars = 2 * 1024 * 1024;
constexpr int kMaxPreviewSnippetChars = 65536;
constexpr double kMinWcagContrast = 4.5;

struct ThemePalette {
    bool light = false;
    QString background;
    QString surface;
    QString explicitBodyBg;
    QString codeBg;
    QString headerBg;
    QString quoteBg;
    QString foreground;
    QString muted;
    QString accent;
    QString border;
    QString red;
    QString green;
    QString yellow;
    QString orange;
    QString blue;
    QString magenta;
    QString cyan;
    QString headerMuted;
    QString codeCyan;
    QString quoteMuted;
    QString quoteBlue;
    QString bodyGreen;
    QString bodyYellow;
    QString fontFamily;
    QString monoFamily;
    int fontSize = 11;
};

QString htmlEscape(const QString &in) {
    QString out;
    out.reserve(in.size() + in.size() / 8);
    for (const QChar c : in) {
        switch (c.unicode()) {
        case '&':
            out += QStringLiteral("&amp;");
            break;
        case '<':
            out += QStringLiteral("&lt;");
            break;
        case '>':
            out += QStringLiteral("&gt;");
            break;
        case '"':
            out += QStringLiteral("&quot;");
            break;
        case '\'':
            out += QStringLiteral("&#39;");
            break;
        default:
            out += c;
            break;
        }
    }
    return out;
}

QString sanitizeFontFamily(const QString &raw, const QString &fallback) {
    QString out;
    for (const QChar c : raw) {
        if (c.isLetterOrNumber() || c == ' ' || c == '-' || c == '_')
            out += c;
    }
    out = out.trimmed();
    return out.isEmpty() ? fallback : htmlEscape(out);
}

QString pickColor(const QVariantMap &map, const QString &key, const QString &fallback, const QString &compositeBg = {}) {
    const QVariant v = map.value(key);
    QColor c;
    if (v.isValid()) {
        if (v.typeId() == QMetaType::QColor) {
            c = v.value<QColor>();
        } else {
            const QString s = v.toString().trimmed();
            if (!s.isEmpty())
                c = QColor::fromString(s);
        }
    }
    if (!c.isValid())
        return fallback;
    if (c.alphaF() < 1.0 && !compositeBg.isEmpty()) {
        const QColor bg = QColor::fromString(compositeBg);
        if (bg.isValid()) {
            const qreal a = c.alphaF();
            c = QColor::fromRgbF(
                std::clamp(c.redF() * a + bg.redF() * (1.0 - a), 0.0, 1.0),
                std::clamp(c.greenF() * a + bg.greenF() * (1.0 - a), 0.0, 1.0),
                std::clamp(c.blueF() * a + bg.blueF() * (1.0 - a), 0.0, 1.0));
        }
    }
    return c.name(QColor::HexRgb);
}

double wcagLuminance(const QColor &c) {
    auto ch = [](double s) {
        return s <= 0.04045 ? s / 12.92 : std::pow((s + 0.055) / 1.055, 2.4);
    };
    return 0.2126 * ch(c.redF()) + 0.7152 * ch(c.greenF()) + 0.0722 * ch(c.blueF());
}

double wcagContrastRatio(const QColor &a, const QColor &b) {
    const double la = wcagLuminance(a);
    const double lb = wcagLuminance(b);
    return (std::max(la, lb) + 0.05) / (std::min(la, lb) + 0.05);
}

QColor blendQColor(const QColor &a, const QColor &b, double t) {
    const double wa = 1.0 - t;
    return QColor::fromRgbF(
        std::clamp(a.redF() * wa + b.redF() * t, 0.0, 1.0),
        std::clamp(a.greenF() * wa + b.greenF() * t, 0.0, 1.0),
        std::clamp(a.blueF() * wa + b.blueF() * t, 0.0, 1.0));
}

// F93: Guarantee WCAG >= 4.5:1 against ALL rendered backgrounds simultaneously.
QString ensureMinContrastAgainstAll(const QString &fgHex, const QStringList &bgsHex,
                                    double minRatio, const QString &fallbackHex = QString()) {
    const QColor fg = QColor::fromString(fgHex);
    QList<QColor> bgs;
    for (const QString &h : bgsHex) {
        const QColor c = QColor::fromString(h);
        if (c.isValid())
            bgs << c;
    }
    if (!fg.isValid() || bgs.isEmpty())
        return fgHex;

    auto meetsAll = [&](const QColor &cand) {
        const QColor quantized(cand.name(QColor::HexRgb));
        for (const QColor &bg : bgs) {
            if (wcagContrastRatio(quantized, bg) < minRatio)
                return false;
        }
        return true;
    };
    if (meetsAll(fg))
        return fg.name(QColor::HexRgb);

    auto minRatioFor = [&](const QColor &cand) {
        const QColor quantized(cand.name(QColor::HexRgb));
        double worst = 1e9;
        for (const QColor &bg : bgs)
            worst = std::min(worst, wcagContrastRatio(quantized, bg));
        return worst;
    };

    const QColor white(QStringLiteral("#ffffff"));
    const QColor dark(QStringLiteral("#111116"));
    const QColor black(QStringLiteral("#000000"));
    const QList<QColor> targets = (minRatioFor(white) >= minRatioFor(dark))
        ? QList<QColor>{white, dark, black}
        : QList<QColor>{dark, black, white};

    for (const QColor &target : targets) {
        if (!meetsAll(target))
            continue;
        double lo = 0.0;
        double hi = 1.0;
        for (int step = 0; step < 24; ++step) {
            const double mid = 0.5 * (lo + hi);
            if (meetsAll(blendQColor(fg, target, mid)))
                hi = mid;
            else
                lo = mid;
        }
        const QColor chosen(blendQColor(fg, target, hi).name(QColor::HexRgb));
        return meetsAll(chosen) ? chosen.name(QColor::HexRgb) : target.name(QColor::HexRgb);
    }

    if (!fallbackHex.isEmpty()) {
        const QColor fb = QColor::fromString(fallbackHex);
        if (fb.isValid() && meetsAll(fb))
            return fb.name(QColor::HexRgb);
    }

    QColor best = white;
    double bestRatio = minRatioFor(white);
    for (const QColor &cand : {dark, black}) {
        const double r = minRatioFor(cand);
        if (r > bestRatio) {
            bestRatio = r;
            best = cand;
        }
    }
    return best.name(QColor::HexRgb);
}

QString mixHex(const QString &aHex, const QString &bHex, qreal weightB) {
    const QColor a = QColor::fromString(aHex);
    const QColor b = QColor::fromString(bHex);
    if (!a.isValid() || !b.isValid())
        return aHex;
    const qreal wa = 1.0 - weightB;
    const QColor mixed = QColor::fromRgbF(
        std::clamp(a.redF() * wa + b.redF() * weightB, 0.0, 1.0),
        std::clamp(a.greenF() * wa + b.greenF() * weightB, 0.0, 1.0),
        std::clamp(a.blueF() * wa + b.blueF() * weightB, 0.0, 1.0));
    return mixed.name(QColor::HexRgb);
}

QString clampDerivedBgForContrast(const QString &bgHex, bool light) {
    const QColor bg = QColor::fromString(bgHex);
    if (!bg.isValid())
        return bgHex;
    const QColor anchor(light ? QStringLiteral("#000000") : QStringLiteral("#ffffff"));
    if (wcagContrastRatio(anchor, QColor(bg.name(QColor::HexRgb))) >= 4.6)
        return bg.name(QColor::HexRgb);
    const QColor pushTarget(light ? QStringLiteral("#ffffff") : QStringLiteral("#000000"));
    double lo = 0.0;
    double hi = 1.0;
    for (int step = 0; step < 24; ++step) {
        const double mid = 0.5 * (lo + hi);
        const QColor cand(blendQColor(bg, pushTarget, mid).name(QColor::HexRgb));
        if (wcagContrastRatio(anchor, cand) >= 4.6)
            hi = mid;
        else
            lo = mid;
    }
    return blendQColor(bg, pushTarget, hi).name(QColor::HexRgb);
}

bool backgroundsShareReadableFg(const QStringList &bgsHex, double minRatio) {
    QList<QColor> bgs;
    for (const QString &h : bgsHex) {
        const QColor c = QColor::fromString(h);
        if (c.isValid())
            bgs << c;
    }
    if (bgs.isEmpty())
        return true;
    for (const QColor &anchor : {QColor(QStringLiteral("#ffffff")),
                                 QColor(QStringLiteral("#111116")),
                                 QColor(QStringLiteral("#000000"))}) {
        bool ok = true;
        for (const QColor &bg : bgs) {
            if (wcagContrastRatio(anchor, bg) < minRatio) {
                ok = false;
                break;
            }
        }
        if (ok)
            return true;
    }
    return false;
}

ThemePalette resolvePalette(const QVariantMap &raw) {
    ThemePalette p;
    p.light = raw.value(QStringLiteral("light"), false).toBool();

    p.background = pickColor(raw, QStringLiteral("background"),
                             p.light ? QStringLiteral("#eff1f5") : QStringLiteral("#0e0e10"));
    QString surfRaw = raw.contains(QStringLiteral("surface"))
        ? pickColor(raw, QStringLiteral("surface"), QString(), p.background)
        : pickColor(raw, QStringLiteral("lighter_background"), QString(), p.background);
    if (surfRaw.isEmpty()) {
        surfRaw = clampDerivedBgForContrast(
            mixHex(p.background, p.light ? QStringLiteral("#ffffff") : QStringLiteral("#26262c"),
                   p.light ? 0.55 : 0.45),
            p.light);
    }
    p.surface = surfRaw;

    const QString rawFg = pickColor(raw, QStringLiteral("foreground"),
                                    p.light ? QStringLiteral("#1e2028") : QStringLiteral("#e6e6e9"), p.background);
    const QString rawMuted = pickColor(raw, QStringLiteral("muted"),
                                       p.light ? QStringLiteral("#6c6f85") : QStringLiteral("#7f849c"), p.background);
    const QString rawAccent = pickColor(raw, QStringLiteral("accent"),
                                        p.light ? QStringLiteral("#1e66f5") : QStringLiteral("#ffd60a"), p.background);
    p.border = pickColor(raw, QStringLiteral("border"),
                         mixHex(p.surface, rawFg, p.light ? 0.22 : 0.24), p.background);

    const QString rawRed = pickColor(raw, QStringLiteral("red"),
                                     p.light ? QStringLiteral("#d20f39") : QStringLiteral("#f7768e"), p.background);
    const QString rawGreen = pickColor(raw, QStringLiteral("green"),
                                       p.light ? QStringLiteral("#2b7a1e") : QStringLiteral("#9ece6a"), p.background);
    const QString rawYellow = pickColor(raw, QStringLiteral("yellow"),
                                        p.light ? QStringLiteral("#b56c00") : QStringLiteral("#e0af68"), p.background);
    const QString rawOrange = pickColor(raw, QStringLiteral("orange"),
                                        p.light ? QStringLiteral("#c84d06") : QStringLiteral("#ff9e64"), p.background);
    const QString rawBlue = pickColor(raw, QStringLiteral("blue"),
                                      p.light ? QStringLiteral("#1e66f5") : QStringLiteral("#7aa2f7"), p.background);
    const QString rawMagenta = pickColor(raw, QStringLiteral("magenta"),
                                         p.light ? QStringLiteral("#8839ef") : QStringLiteral("#bb9af7"), p.background);
    const QString rawCyan = pickColor(raw, QStringLiteral("cyan"),
                                      p.light ? QStringLiteral("#0e7a82") : QStringLiteral("#7dcfff"), p.background);

    p.codeBg = clampDerivedBgForContrast(mixHex(p.background, rawFg, p.light ? 0.045 : 0.055), p.light);
    p.headerBg = clampDerivedBgForContrast(mixHex(p.codeBg, rawFg, p.light ? 0.045 : 0.05), p.light);
    p.quoteBg = clampDerivedBgForContrast(mixHex(p.surface, rawAccent, p.light ? 0.06 : 0.07), p.light);

    // F93: Resolve each foreground against its exact rendered background(s) so WCAG >= 4.5:1 always holds.
    auto resolveForPreferredOrPrimary = [&](const QString &fgHex, const QString &primaryBg, const QString &secondaryBg) {
        const QString both = ensureMinContrastAgainstAll(fgHex, {primaryBg, secondaryBg}, kMinWcagContrast);
        const QColor bCol(both);
        const QColor pCol(primaryBg);
        const QColor sCol(secondaryBg);
        if (bCol.isValid() && pCol.isValid() && sCol.isValid()
            && wcagContrastRatio(bCol, pCol) >= kMinWcagContrast
            && wcagContrastRatio(bCol, sCol) >= kMinWcagContrast) {
            return both;
        }
        return ensureMinContrastAgainstAll(fgHex, {primaryBg}, kMinWcagContrast);
    };

    const bool compatMainBgs = backgroundsShareReadableFg({p.background, p.surface}, kMinWcagContrast);
    QStringList mainBgs;
    if (compatMainBgs) {
        mainBgs = {p.background, p.surface};
    } else {
        p.explicitBodyBg = clampDerivedBgForContrast(p.background, p.light);
        mainBgs = {p.explicitBodyBg};
    }

    QStringList fgBgs = mainBgs;
    if (backgroundsShareReadableFg(QStringList{p.codeBg} + mainBgs, kMinWcagContrast))
        fgBgs.prepend(p.codeBg);
    p.foreground = ensureMinContrastAgainstAll(rawFg, fgBgs, kMinWcagContrast);
    p.muted = ensureMinContrastAgainstAll(rawMuted, mainBgs, kMinWcagContrast, p.foreground);
    p.accent = ensureMinContrastAgainstAll(rawAccent, mainBgs, kMinWcagContrast, p.foreground);
    p.red = resolveForPreferredOrPrimary(rawRed, p.codeBg, p.background);
    p.green = resolveForPreferredOrPrimary(rawGreen, p.codeBg, p.background);
    p.yellow = resolveForPreferredOrPrimary(rawYellow, p.codeBg, p.background);
    p.orange = resolveForPreferredOrPrimary(rawOrange, p.codeBg, p.background);
    p.blue = ensureMinContrastAgainstAll(rawBlue, mainBgs, kMinWcagContrast, p.foreground);
    p.magenta = resolveForPreferredOrPrimary(rawMagenta, p.codeBg, p.background);
    p.cyan = resolveForPreferredOrPrimary(rawCyan, p.codeBg, p.background);

    p.headerMuted = resolveForPreferredOrPrimary(rawMuted, p.headerBg, p.background);
    p.codeCyan = p.cyan;
    p.quoteMuted = ensureMinContrastAgainstAll(rawMuted, {p.quoteBg}, kMinWcagContrast);
    p.quoteBlue = ensureMinContrastAgainstAll(rawBlue, {p.quoteBg}, kMinWcagContrast);
    p.bodyGreen = ensureMinContrastAgainstAll(rawGreen, mainBgs, kMinWcagContrast, p.foreground);
    p.bodyYellow = ensureMinContrastAgainstAll(rawYellow, mainBgs, kMinWcagContrast, p.foreground);

    p.fontFamily = sanitizeFontFamily(raw.value(QStringLiteral("fontFamily")).toString(),
                                      QStringLiteral("sans-serif"));
    p.monoFamily = sanitizeFontFamily(raw.value(QStringLiteral("monoFamily")).toString(),
                                      QStringLiteral("monospace"));
    const int fs = raw.value(QStringLiteral("fontSize"), 11).toInt();
    p.fontSize = std::clamp(fs > 0 ? fs : 11, 9, 28);
    return p;
}

ThemePalette makeCodePalette(const ThemePalette &p, const QVariantMap &raw) {
    ThemePalette c = p;
    const QString rawFg = pickColor(raw, QStringLiteral("foreground"),
                                    p.light ? QStringLiteral("#1e2028") : QStringLiteral("#e6e6e9"), p.codeBg);
    const QString rawMuted = pickColor(raw, QStringLiteral("muted"),
                                       p.light ? QStringLiteral("#6c6f85") : QStringLiteral("#7f849c"), p.codeBg);
    const QString rawBlue = pickColor(raw, QStringLiteral("blue"),
                                      p.light ? QStringLiteral("#1e66f5") : QStringLiteral("#7aa2f7"), p.codeBg);
    auto resolveCodeFg = [&](const QString &fgHex) {
        const QString both = ensureMinContrastAgainstAll(fgHex, {p.codeBg, p.background}, kMinWcagContrast);
        const QColor bCol(both), cCol(p.codeBg), bgCol(p.background);
        if (bCol.isValid() && cCol.isValid() && bgCol.isValid()
            && wcagContrastRatio(bCol, cCol) >= kMinWcagContrast
            && wcagContrastRatio(bCol, bgCol) >= kMinWcagContrast) {
            return both;
        }
        return ensureMinContrastAgainstAll(fgHex, {p.codeBg}, kMinWcagContrast);
    };
    c.foreground = resolveCodeFg(rawFg);
    c.muted = resolveCodeFg(rawMuted);
    c.blue = resolveCodeFg(rawBlue);
    return c;
}

ThemePalette makeQuotePalette(const ThemePalette &p) {
    ThemePalette q = p;
    q.foreground = ensureMinContrastAgainstAll(p.foreground, {p.quoteBg}, kMinWcagContrast);
    q.muted = p.quoteMuted;
    q.blue = p.quoteBlue;
    return q;
}

ThemePalette makeHeaderPalette(const ThemePalette &p, const QVariantMap &raw) {
    ThemePalette h = p;
    const QString rawMuted = pickColor(raw, QStringLiteral("muted"),
                                       p.light ? QStringLiteral("#6c6f85") : QStringLiteral("#7f849c"), p.headerBg);
    const QString rawAccent = pickColor(raw, QStringLiteral("accent"),
                                        p.light ? QStringLiteral("#1e66f5") : QStringLiteral("#ffd60a"), p.headerBg);
    const QString rawBlue = pickColor(raw, QStringLiteral("blue"),
                                      p.light ? QStringLiteral("#1e66f5") : QStringLiteral("#7aa2f7"), p.headerBg);
    h.foreground = ensureMinContrastAgainstAll(p.foreground, {p.headerBg}, kMinWcagContrast);
    h.muted = ensureMinContrastAgainstAll(rawMuted, {p.headerBg}, kMinWcagContrast, h.foreground);
    h.accent = ensureMinContrastAgainstAll(rawAccent, {p.headerBg}, kMinWcagContrast, h.foreground);
    h.blue = ensureMinContrastAgainstAll(rawBlue, {p.headerBg}, kMinWcagContrast, h.foreground);
    return h;
}

QString spanColor(const QString &text, const QString &hex, bool bold = false, bool italic = false) {
    if (text.isEmpty())
        return {};
    QString style = QStringLiteral("color:%1;").arg(hex);
    if (bold)
        style += QStringLiteral(" font-weight:600;");
    if (italic)
        style += QStringLiteral(" font-style:italic;");
    return QStringLiteral("<span style=\"%1\">%2</span>").arg(style, htmlEscape(text));
}

bool isSafeExternalUrl(const QString &rawUrl) {
    if (rawUrl.isEmpty())
        return false;
    for (const QChar c : rawUrl) {
        if (c.isSpace() || c.unicode() < 0x20 || c.unicode() == 0x7f)
            return false;
    }
    const QString low = rawUrl.toLower();
    return low.startsWith(QStringLiteral("http://")) || low.startsWith(QStringLiteral("https://"));
}

// ---------------- Syntax Highlighter ----------------

enum class LangKind {
    Plain,
    Shell,
    Python,
    CFamily,
    Sql,
    Json,
    Jsonc,
    Config,
    Diff,
    Markup,
    Css,
};

struct LangSpec {
    LangKind kind = LangKind::Plain;
    QString canonicalLabel;
    QString cSubKind; // c, cpp, qml, js, ts, go, rust
};

LangSpec classifyLanguage(const QString &rawLang) {
    const QString l = rawLang.trimmed().toLower();
    if (l.isEmpty())
        return {LangKind::Plain, {}, {}};
    if (l == QLatin1String("sh") || l == QLatin1String("bash") || l == QLatin1String("zsh")
        || l == QLatin1String("shell") || l == QLatin1String("console")) {
        return {LangKind::Shell, l, {}};
    }
    if (l == QLatin1String("py") || l == QLatin1String("python") || l == QLatin1String("python3"))
        return {LangKind::Python, QStringLiteral("python"), {}};
    if (l == QLatin1String("c"))
        return {LangKind::CFamily, QStringLiteral("c"), QStringLiteral("c")};
    if (l == QLatin1String("cpp") || l == QLatin1String("c++") || l == QLatin1String("cc")
        || l == QLatin1String("cxx") || l == QLatin1String("h") || l == QLatin1String("hpp")) {
        return {LangKind::CFamily, l, QStringLiteral("cpp")};
    }
    if (l == QLatin1String("qml"))
        return {LangKind::CFamily, QStringLiteral("qml"), QStringLiteral("qml")};
    if (l == QLatin1String("js") || l == QLatin1String("javascript"))
        return {LangKind::CFamily, l, QStringLiteral("js")};
    if (l == QLatin1String("ts") || l == QLatin1String("typescript"))
        return {LangKind::CFamily, l, QStringLiteral("ts")};
    if (l == QLatin1String("go") || l == QLatin1String("golang"))
        return {LangKind::CFamily, QStringLiteral("go"), QStringLiteral("go")};
    if (l == QLatin1String("rust") || l == QLatin1String("rs"))
        return {LangKind::CFamily, l, QStringLiteral("rust")};
    if (l == QLatin1String("sql") || l == QLatin1String("sqlite"))
        return {LangKind::Sql, l, {}};
    if (l == QLatin1String("json"))
        return {LangKind::Json, QStringLiteral("json"), {}};
    if (l == QLatin1String("jsonc"))
        return {LangKind::Jsonc, QStringLiteral("jsonc"), {}};
    if (l == QLatin1String("yaml") || l == QLatin1String("yml") || l == QLatin1String("toml")
        || l == QLatin1String("ini") || l == QLatin1String("conf") || l == QLatin1String("cfg")
        || l == QLatin1String("hypr") || l == QLatin1String("hyprlang") || l == QLatin1String("env")) {
        return {LangKind::Config, l, {}};
    }
    if (l == QLatin1String("diff") || l == QLatin1String("patch"))
        return {LangKind::Diff, l, {}};
    if (l == QLatin1String("html") || l == QLatin1String("xml") || l == QLatin1String("svg"))
        return {LangKind::Markup, l, {}};
    if (l == QLatin1String("css") || l == QLatin1String("qss"))
        return {LangKind::Css, l, {}};
    return {LangKind::Plain, l, {}};
}

QString autoDetectUnlabeledLanguage(const QString &code) {
    if (code.startsWith(QStringLiteral("#!/"))) {
        const int nl = code.indexOf('\n');
        const QString first = (nl >= 0 ? code.left(nl) : code).toLower();
        if (first.contains(QStringLiteral("python")))
            return QStringLiteral("python");
        if (first.contains(QStringLiteral("sh")) || first.contains(QStringLiteral("zsh")))
            return QStringLiteral("bash");
    }
    if (code.startsWith(QStringLiteral("diff --git ")))
        return QStringLiteral("diff");
    const QString trimmed = code.trimmed();
    if (trimmed.size() <= 65536 && (trimmed.startsWith('{') || trimmed.startsWith('['))) {
        const QJsonDocument doc = QJsonDocument::fromJson(trimmed.toUtf8());
        if (doc.isObject() || doc.isArray())
            return QStringLiteral("json");
    }
    return {};
}

bool isIdentStart(QChar c) {
    return c.isLetter() || c == '_';
}

bool isIdentChar(QChar c) {
    return c.isLetterOrNumber() || c == '_';
}

int scanNumberEnd(const QString &s, int pos) {
    const int n = s.size();
    int i = pos;
    if (i + 1 < n && s[i] == '0' && (s[i + 1] == 'x' || s[i + 1] == 'X' || s[i + 1] == 'b' || s[i + 1] == 'B'
                                     || s[i + 1] == 'o' || s[i + 1] == 'O')) {
        i += 2;
        while (i < n && (s[i].isLetterOrNumber() || s[i] == '_'))
            ++i;
        return i;
    }
    while (i < n && (s[i].isDigit() || s[i] == '_'))
        ++i;
    if (i + 1 < n && s[i] == '.' && s[i + 1].isDigit()) {
        ++i;
        while (i < n && (s[i].isDigit() || s[i] == '_'))
            ++i;
    }
    if (i < n && (s[i] == 'e' || s[i] == 'E')) {
        int j = i + 1;
        if (j < n && (s[j] == '+' || s[j] == '-'))
            ++j;
        if (j < n && s[j].isDigit()) {
            i = j;
            while (i < n && (s[i].isDigit() || s[i] == '_'))
                ++i;
        }
    }
    // Optional C++/Rust numeric suffixes (u, l, f, u32, usize, etc.)
    while (i < n && (s[i].isLetterOrNumber() || s[i] == '_'))
        ++i;
    return i;
}

int scanQuotedEnd(const QString &s, int pos, QChar quote, bool allowEscape, bool stopAtNewline) {
    const int n = s.size();
    int i = pos + 1;
    while (i < n) {
        const QChar c = s[i];
        if (stopAtNewline && c == '\n')
            break;
        if (allowEscape && c == '\\' && i + 1 < n) {
            i += 2;
            continue;
        }
        if (c == quote) {
            if (!allowEscape && i + 1 < n && s[i + 1] == quote) {
                i += 2; // SQL '' doubled quote
                continue;
            }
            return i + 1;
        }
        ++i;
    }
    return i;
}

QString highlightShell(const QString &code, const ThemePalette &p) {
    static const QSet<QString> kKeywords = {
        QStringLiteral("if"),       QStringLiteral("then"),    QStringLiteral("elif"),
        QStringLiteral("else"),     QStringLiteral("fi"),      QStringLiteral("for"),
        QStringLiteral("while"),    QStringLiteral("until"),   QStringLiteral("do"),
        QStringLiteral("done"),     QStringLiteral("case"),    QStringLiteral("esac"),
        QStringLiteral("in"),       QStringLiteral("function"),QStringLiteral("return"),
        QStringLiteral("local"),    QStringLiteral("export"),  QStringLiteral("readonly"),
        QStringLiteral("declare"),  QStringLiteral("unset"),   QStringLiteral("set"),
        QStringLiteral("source"),   QStringLiteral("exit"),    QStringLiteral("break"),
        QStringLiteral("continue"), QStringLiteral("shift"),   QStringLiteral("trap"),
        QStringLiteral("exec"),     QStringLiteral("eval"),
    };
    static const QSet<QString> kBuiltins = {
        QStringLiteral("echo"),     QStringLiteral("printf"),  QStringLiteral("cd"),
        QStringLiteral("pwd"),      QStringLiteral("test"),    QStringLiteral("true"),
        QStringLiteral("false"),    QStringLiteral("mkdir"),   QStringLiteral("rm"),
        QStringLiteral("cp"),       QStringLiteral("mv"),      QStringLiteral("ln"),
        QStringLiteral("chmod"),    QStringLiteral("chown"),   QStringLiteral("cat"),
        QStringLiteral("grep"),     QStringLiteral("rg"),      QStringLiteral("sed"),
        QStringLiteral("awk"),      QStringLiteral("find"),    QStringLiteral("git"),
        QStringLiteral("systemctl"),QStringLiteral("journalctl"),QStringLiteral("pacman"),
        QStringLiteral("sqlite3"),  QStringLiteral("python"),  QStringLiteral("python3"),
        QStringLiteral("cmake"),    QStringLiteral("make"),    QStringLiteral("curl"),
        QStringLiteral("sudo"),     QStringLiteral("docker"),
    };

    QString out;
    out.reserve(code.size() * 2);
    const int n = code.size();
    int i = 0;
    while (i < n) {
        if (out.size() > kMaxHtmlOutputChars)
            return {};
        const QChar c = code[i];
        const bool atBoundary = (i == 0 || code[i - 1].isSpace() || code[i - 1] == ';'
                                 || code[i - 1] == '(' || code[i - 1] == '|' || code[i - 1] == '&');
        if (c == '#' && atBoundary) {
            const int nl = code.indexOf('\n', i);
            const int end = nl >= 0 ? nl : n;
            out += spanColor(code.mid(i, end - i), p.muted, false, true);
            i = end;
            continue;
        }
        if (c == '\'') {
            const int end = scanQuotedEnd(code, i, '\'', false, false);
            out += spanColor(code.mid(i, end - i), p.green);
            i = end;
            continue;
        }
        if (c == '"') {
            int j = i + 1;
            out += spanColor(QStringLiteral("\""), p.green);
            int segStart = j;
            while (j < n) {
                if (code[j] == '\\' && j + 1 < n) {
                    j += 2;
                    continue;
                }
                if (code[j] == '"')
                    break;
                if (code[j] == '$' && j + 1 < n && (isIdentStart(code[j + 1]) || code[j + 1] == '{' || code[j + 1].isDigit())) {
                    if (j > segStart)
                        out += spanColor(code.mid(segStart, j - segStart), p.green);
                    int vEnd = j + 1;
                    if (code[vEnd] == '{') {
                        const int close = code.indexOf('}', vEnd + 1);
                        vEnd = close >= 0 ? close + 1 : n;
                    } else {
                        while (vEnd < n && isIdentChar(code[vEnd]))
                            ++vEnd;
                    }
                    out += spanColor(code.mid(j, vEnd - j), p.orange);
                    j = vEnd;
                    segStart = j;
                    continue;
                }
                ++j;
            }
            if (j > segStart)
                out += spanColor(code.mid(segStart, j - segStart), p.green);
            if (j < n && code[j] == '"') {
                out += spanColor(QStringLiteral("\""), p.green);
                ++j;
            }
            i = j;
            continue;
        }
        if (c == '$') {
            int end = i + 1;
            if (end < n && code[end] == '{') {
                const int close = code.indexOf('}', end + 1);
                end = close >= 0 ? close + 1 : n;
            } else if (end < n && code[end] == '(') {
                out += spanColor(QStringLiteral("$("), p.orange);
                i += 2;
                continue;
            } else if (end < n && (isIdentStart(code[end]) || code[end].isDigit() || code[end] == '?' || code[end] == '@' || code[end] == '#')) {
                if (isIdentStart(code[end])) {
                    while (end < n && isIdentChar(code[end]))
                        ++end;
                } else {
                    ++end;
                }
            }
            if (end > i + 1) {
                out += spanColor(code.mid(i, end - i), p.orange);
                i = end;
                continue;
            }
        }
        if (c == '-' && atBoundary && i + 1 < n && (code[i + 1] == '-' || code[i + 1].isLetter())) {
            int end = i + 1;
            while (end < n && (code[end].isLetterOrNumber() || code[end] == '-' || code[end] == '_'))
                ++end;
            out += spanColor(code.mid(i, end - i), p.cyan);
            i = end;
            continue;
        }
        if (isIdentStart(c)) {
            int end = i + 1;
            while (end < n && (isIdentChar(code[end]) || code[end] == '-'))
                ++end;
            const QString word = code.mid(i, end - i);
            if (end < n && code[end] == '=') {
                out += spanColor(word, p.yellow);
            } else if (kKeywords.contains(word)) {
                out += spanColor(word, p.magenta, true);
            } else if (kBuiltins.contains(word)) {
                out += spanColor(word, p.blue);
            } else {
                out += htmlEscape(word);
            }
            i = end;
            continue;
        }
        if (c.isDigit() && atBoundary) {
            const int end = scanNumberEnd(code, i);
            out += spanColor(code.mid(i, end - i), p.orange);
            i = end;
            continue;
        }
        out += htmlEscape(code.mid(i, 1));
        ++i;
    }
    return out;
}

QString highlightPython(const QString &code, const ThemePalette &p) {
    static const QSet<QString> kKeywords = {
        QStringLiteral("False"),   QStringLiteral("None"),     QStringLiteral("True"),
        QStringLiteral("and"),     QStringLiteral("as"),       QStringLiteral("assert"),
        QStringLiteral("async"),   QStringLiteral("await"),    QStringLiteral("break"),
        QStringLiteral("class"),   QStringLiteral("continue"), QStringLiteral("def"),
        QStringLiteral("del"),     QStringLiteral("elif"),     QStringLiteral("else"),
        QStringLiteral("except"),  QStringLiteral("finally"),  QStringLiteral("for"),
        QStringLiteral("from"),    QStringLiteral("global"),   QStringLiteral("if"),
        QStringLiteral("import"),  QStringLiteral("in"),       QStringLiteral("is"),
        QStringLiteral("lambda"),  QStringLiteral("nonlocal"), QStringLiteral("not"),
        QStringLiteral("or"),      QStringLiteral("pass"),     QStringLiteral("raise"),
        QStringLiteral("return"),  QStringLiteral("try"),      QStringLiteral("while"),
        QStringLiteral("with"),    QStringLiteral("yield"),    QStringLiteral("match"),
        QStringLiteral("case"),
    };
    static const QSet<QString> kBuiltins = {
        QStringLiteral("print"),     QStringLiteral("len"),       QStringLiteral("range"),
        QStringLiteral("str"),       QStringLiteral("int"),       QStringLiteral("float"),
        QStringLiteral("bool"),      QStringLiteral("list"),      QStringLiteral("dict"),
        QStringLiteral("set"),       QStringLiteral("tuple"),     QStringLiteral("bytes"),
        QStringLiteral("Path"),      QStringLiteral("Exception"), QStringLiteral("ValueError"),
        QStringLiteral("OSError"),   QStringLiteral("isinstance"),QStringLiteral("enumerate"),
        QStringLiteral("sorted"),    QStringLiteral("any"),       QStringLiteral("all"),
        QStringLiteral("open"),      QStringLiteral("super"),     QStringLiteral("self"),
    };

    QString out;
    out.reserve(code.size() * 2);
    const int n = code.size();
    int i = 0;
    QString expectIdentColor;
    while (i < n) {
        if (out.size() > kMaxHtmlOutputChars)
            return {};
        const QChar c = code[i];
        if (c == '#') {
            const int nl = code.indexOf('\n', i);
            const int end = nl >= 0 ? nl : n;
            out += spanColor(code.mid(i, end - i), p.muted, false, true);
            i = end;
            expectIdentColor.clear();
            continue;
        }
        if (c == '@' && (i == 0 || code[i - 1] == '\n' || code[i - 1].isSpace())) {
            int end = i + 1;
            while (end < n && (isIdentChar(code[end]) || code[end] == '.'))
                ++end;
            out += spanColor(code.mid(i, end - i), p.cyan);
            i = end;
            expectIdentColor.clear();
            continue;
        }
        // String prefixes (f, r, b, u, fr, rf, etc.)
        int qStart = i;
        if ((c == 'f' || c == 'F' || c == 'r' || c == 'R' || c == 'b' || c == 'B' || c == 'u' || c == 'U')
            && (i == 0 || !isIdentChar(code[i - 1]))) {
            int k = i + 1;
            if (k < n && (code[k] == 'f' || code[k] == 'F' || code[k] == 'r' || code[k] == 'R'))
                ++k;
            if (k < n && (code[k] == '"' || code[k] == '\''))
                qStart = k;
        }
        if (code[qStart] == '"' || code[qStart] == '\'') {
            const QChar q = code[qStart];
            const bool triple = (qStart + 2 < n && code[qStart + 1] == q && code[qStart + 2] == q);
            int end = qStart + (triple ? 3 : 1);
            if (triple) {
                while (end < n) {
                    if (code[end] == '\\' && end + 1 < n) {
                        end += 2;
                        continue;
                    }
                    if (end + 2 < n && code[end] == q && code[end + 1] == q && code[end + 2] == q) {
                        end += 3;
                        break;
                    }
                    ++end;
                }
            } else {
                end = scanQuotedEnd(code, qStart, q, true, true);
            }
            out += spanColor(code.mid(i, end - i), p.green);
            i = end;
            expectIdentColor.clear();
            continue;
        }
        if (isIdentStart(c)) {
            int end = i + 1;
            while (end < n && isIdentChar(code[end]))
                ++end;
            const QString word = code.mid(i, end - i);
            if (!expectIdentColor.isEmpty()) {
                out += spanColor(word, expectIdentColor, true);
                expectIdentColor.clear();
            } else if (word == QLatin1String("True") || word == QLatin1String("False") || word == QLatin1String("None")) {
                out += spanColor(word, p.orange);
            } else if (kKeywords.contains(word)) {
                out += spanColor(word, p.magenta, true);
                if (word == QLatin1String("def"))
                    expectIdentColor = p.blue;
                else if (word == QLatin1String("class"))
                    expectIdentColor = p.yellow;
            } else if (kBuiltins.contains(word)) {
                out += spanColor(word, word == QLatin1String("self") ? p.red : p.cyan);
            } else if (end < n && code[end] == '(') {
                out += spanColor(word, p.blue);
            } else {
                out += htmlEscape(word);
            }
            i = end;
            continue;
        }
        if (c.isDigit()) {
            const int end = scanNumberEnd(code, i);
            out += spanColor(code.mid(i, end - i), p.orange);
            i = end;
            expectIdentColor.clear();
            continue;
        }
        if (!c.isSpace())
            expectIdentColor.clear();
        out += htmlEscape(code.mid(i, 1));
        ++i;
    }
    return out;
}

QString highlightCFamily(const QString &code, const QString &subKind, const ThemePalette &p) {
    static const QSet<QString> kCommonKeywords = {
        QStringLiteral("if"),       QStringLiteral("else"),     QStringLiteral("for"),
        QStringLiteral("while"),    QStringLiteral("do"),       QStringLiteral("switch"),
        QStringLiteral("case"),     QStringLiteral("default"),  QStringLiteral("break"),
        QStringLiteral("continue"), QStringLiteral("return"),   QStringLiteral("const"),
        QStringLiteral("struct"),   QStringLiteral("enum"),     QStringLiteral("class"),
        QStringLiteral("public"),   QStringLiteral("private"),  QStringLiteral("protected"),
        QStringLiteral("virtual"),  QStringLiteral("override"), QStringLiteral("namespace"),
        QStringLiteral("using"),    QStringLiteral("template"), QStringLiteral("typename"),
        QStringLiteral("auto"),     QStringLiteral("static"),   QStringLiteral("inline"),
        QStringLiteral("constexpr"),QStringLiteral("explicit"), QStringLiteral("new"),
        QStringLiteral("delete"),   QStringLiteral("try"),      QStringLiteral("catch"),
        QStringLiteral("throw"),    QStringLiteral("import"),   QStringLiteral("export"),
        QStringLiteral("function"), QStringLiteral("var"),      QStringLiteral("let"),
        QStringLiteral("async"),    QStringLiteral("await"),    QStringLiteral("property"),
        QStringLiteral("readonly"), QStringLiteral("signal"),   QStringLiteral("required"),
        QStringLiteral("func"),     QStringLiteral("package"),  QStringLiteral("type"),
        QStringLiteral("defer"),    QStringLiteral("go"),       QStringLiteral("select"),
        QStringLiteral("chan"),     QStringLiteral("range"),    QStringLiteral("fn"),
        QStringLiteral("pub"),      QStringLiteral("mod"),      QStringLiteral("use"),
        QStringLiteral("impl"),     QStringLiteral("trait"),    QStringLiteral("match"),
        QStringLiteral("mut"),      QStringLiteral("unsafe"),   QStringLiteral("where"),
        QStringLiteral("loop"),     QStringLiteral("as"),       QStringLiteral("in"),
        QStringLiteral("sizeof"),   QStringLiteral("interface"),QStringLiteral("extends"),
    };
    static const QSet<QString> kConstants = {
        QStringLiteral("true"),    QStringLiteral("false"),   QStringLiteral("nullptr"),
        QStringLiteral("NULL"),    QStringLiteral("null"),    QStringLiteral("undefined"),
        QStringLiteral("nil"),     QStringLiteral("this"),    QStringLiteral("self"),
        QStringLiteral("Self"),    QStringLiteral("Some"),    QStringLiteral("None"),
        QStringLiteral("Ok"),      QStringLiteral("Err"),
    };
    static const QSet<QString> kTypes = {
        QStringLiteral("void"),    QStringLiteral("bool"),    QStringLiteral("char"),
        QStringLiteral("int"),     QStringLiteral("long"),    QStringLiteral("float"),
        QStringLiteral("double"),  QStringLiteral("size_t"),  QStringLiteral("uint64_t"),
        QStringLiteral("quint64"), QStringLiteral("qint64"),  QStringLiteral("QString"),
        QStringLiteral("QStringList"),QStringLiteral("QVariantMap"),QStringLiteral("QVariantList"),
        QStringLiteral("QVariant"),QStringLiteral("QColor"),  QStringLiteral("QObject"),
        QStringLiteral("string"),  QStringLiteral("number"),  QStringLiteral("boolean"),
        QStringLiteral("usize"),   QStringLiteral("isize"),   QStringLiteral("u8"),
        QStringLiteral("u16"),     QStringLiteral("u32"),     QStringLiteral("u64"),
        QStringLiteral("i32"),     QStringLiteral("i64"),     QStringLiteral("str"),
        QStringLiteral("String"),  QStringLiteral("Vec"),     QStringLiteral("Option"),
        QStringLiteral("Result"),  QStringLiteral("error"),   QStringLiteral("byte"),
    };

    QString out;
    out.reserve(code.size() * 2);
    const int n = code.size();
    int i = 0;
    while (i < n) {
        if (out.size() > kMaxHtmlOutputChars)
            return {};
        const QChar c = code[i];
        // Line comment
        if (c == '/' && i + 1 < n && code[i + 1] == '/') {
            const int nl = code.indexOf('\n', i);
            const int end = nl >= 0 ? nl : n;
            out += spanColor(code.mid(i, end - i), p.muted, false, true);
            i = end;
            continue;
        }
        // Block comment
        if (c == '/' && i + 1 < n && code[i + 1] == '*') {
            const int close = code.indexOf(QStringLiteral("*/"), i + 2);
            const int end = close >= 0 ? close + 2 : n;
            out += spanColor(code.mid(i, end - i), p.muted, false, true);
            i = end;
            continue;
        }
        // Preprocessor (#include / #define / #pragma) or Rust attributes (#[...], #![...])
        if (c == '#') {
            if (subKind == QLatin1String("rust") && i + 1 < n
                && (code[i + 1] == '[' || (code[i + 1] == '!' && i + 2 < n && code[i + 2] == '['))) {
                const int close = code.indexOf(']', i + 1);
                const int end = close >= 0 ? close + 1 : n;
                out += spanColor(code.mid(i, end - i), p.cyan);
                i = end;
                continue;
            }
            if ((subKind == QLatin1String("c") || subKind == QLatin1String("cpp"))
                && (i == 0 || code[i - 1] == '\n' || code[i - 1].isSpace())) {
                const int nl = code.indexOf('\n', i);
                const int end = nl >= 0 ? nl : n;
                out += spanColor(code.mid(i, end - i), p.magenta);
                i = end;
                continue;
            }
        }
        // Strings / backtick templates
        if (c == '"' || c == '`' || (c == '\'' && subKind != QLatin1String("rust"))) {
            const int end = scanQuotedEnd(code, i, c, c != '`', c != '`');
            out += spanColor(code.mid(i, end - i), p.green);
            i = end;
            continue;
        }
        // Rust single-quoted char vs lifetime ('a)
        if (c == '\'' && subKind == QLatin1String("rust")) {
            if (i + 1 < n && isIdentStart(code[i + 1]) && (i + 2 >= n || code[i + 2] != '\'')) {
                int end = i + 2;
                while (end < n && isIdentChar(code[end]))
                    ++end;
                out += spanColor(code.mid(i, end - i), p.orange);
                i = end;
                continue;
            }
            const int end = scanQuotedEnd(code, i, '\'', true, true);
            out += spanColor(code.mid(i, end - i), p.green);
            i = end;
            continue;
        }
        if (isIdentStart(c)) {
            int end = i + 1;
            while (end < n && isIdentChar(code[end]))
                ++end;
            const QString word = code.mid(i, end - i);
            if (kConstants.contains(word)) {
                out += spanColor(word, p.orange);
            } else if (kCommonKeywords.contains(word)) {
                out += spanColor(word, p.magenta, true);
            } else if (kTypes.contains(word) || (word[0].isUpper() && word.size() > 1)) {
                out += spanColor(word, p.yellow);
            } else if (end < n && (code[end] == '(' || (code[end] == '!' && subKind == QLatin1String("rust")))) {
                out += spanColor(word, p.blue);
            } else {
                out += htmlEscape(word);
            }
            i = end;
            continue;
        }
        if (c.isDigit()) {
            const int end = scanNumberEnd(code, i);
            out += spanColor(code.mid(i, end - i), p.orange);
            i = end;
            continue;
        }
        out += htmlEscape(code.mid(i, 1));
        ++i;
    }
    return out;
}

QString highlightSql(const QString &code, const ThemePalette &p) {
    static const QSet<QString> kSqlKeywords = {
        QStringLiteral("SELECT"),   QStringLiteral("FROM"),    QStringLiteral("WHERE"),
        QStringLiteral("INSERT"),   QStringLiteral("INTO"),    QStringLiteral("VALUES"),
        QStringLiteral("UPDATE"),   QStringLiteral("SET"),     QStringLiteral("DELETE"),
        QStringLiteral("CREATE"),   QStringLiteral("TABLE"),   QStringLiteral("VIRTUAL"),
        QStringLiteral("USING"),    QStringLiteral("INDEX"),   QStringLiteral("DROP"),
        QStringLiteral("ALTER"),    QStringLiteral("ADD"),     QStringLiteral("PRIMARY"),
        QStringLiteral("KEY"),      QStringLiteral("UNIQUE"),  QStringLiteral("NOT"),
        QStringLiteral("NULL"),     QStringLiteral("DEFAULT"), QStringLiteral("CHECK"),
        QStringLiteral("AND"),      QStringLiteral("OR"),      QStringLiteral("IN"),
        QStringLiteral("LIKE"),     QStringLiteral("ESCAPE"),  QStringLiteral("MATCH"),
        QStringLiteral("JOIN"),     QStringLiteral("LEFT"),    QStringLiteral("ON"),
        QStringLiteral("ORDER"),    QStringLiteral("BY"),      QStringLiteral("ASC"),
        QStringLiteral("DESC"),     QStringLiteral("GROUP"),   QStringLiteral("LIMIT"),
        QStringLiteral("EXCEPT"),   QStringLiteral("UNION"),   QStringLiteral("DISTINCT"),
        QStringLiteral("AS"),       QStringLiteral("CASE"),    QStringLiteral("WHEN"),
        QStringLiteral("THEN"),     QStringLiteral("ELSE"),    QStringLiteral("END"),
        QStringLiteral("BEGIN"),    QStringLiteral("IMMEDIATE"),QStringLiteral("COMMIT"),
        QStringLiteral("ROLLBACK"), QStringLiteral("PRAGMA"),  QStringLiteral("IF"),
        QStringLiteral("EXISTS"),   QStringLiteral("COALESCE"),QStringLiteral("COUNT"),
        QStringLiteral("TEXT"),     QStringLiteral("INTEGER"), QStringLiteral("BLOB"),
        QStringLiteral("FTS5"),     QStringLiteral("UNINDEXED"),QStringLiteral("CONFLICT"),
        QStringLiteral("DO"),
    };

    QString out;
    out.reserve(code.size() * 2);
    const int n = code.size();
    int i = 0;
    while (i < n) {
        if (out.size() > kMaxHtmlOutputChars)
            return {};
        const QChar c = code[i];
        if (c == '-' && i + 1 < n && code[i + 1] == '-') {
            const int nl = code.indexOf('\n', i);
            const int end = nl >= 0 ? nl : n;
            out += spanColor(code.mid(i, end - i), p.muted, false, true);
            i = end;
            continue;
        }
        if (c == '/' && i + 1 < n && code[i + 1] == '*') {
            const int close = code.indexOf(QStringLiteral("*/"), i + 2);
            const int end = close >= 0 ? close + 2 : n;
            out += spanColor(code.mid(i, end - i), p.muted, false, true);
            i = end;
            continue;
        }
        if (c == '\'') {
            const int end = scanQuotedEnd(code, i, '\'', false, false);
            out += spanColor(code.mid(i, end - i), p.green);
            i = end;
            continue;
        }
        if (c == '"') {
            const int end = scanQuotedEnd(code, i, '"', false, true);
            out += spanColor(code.mid(i, end - i), p.cyan);
            i = end;
            continue;
        }
        if (isIdentStart(c)) {
            int end = i + 1;
            while (end < n && isIdentChar(code[end]))
                ++end;
            const QString word = code.mid(i, end - i);
            if (kSqlKeywords.contains(word.toUpper()))
                out += spanColor(word, p.magenta, true);
            else if (end < n && code[end] == '(')
                out += spanColor(word, p.blue);
            else
                out += htmlEscape(word);
            i = end;
            continue;
        }
        if (c.isDigit()) {
            const int end = scanNumberEnd(code, i);
            out += spanColor(code.mid(i, end - i), p.orange);
            i = end;
            continue;
        }
        out += htmlEscape(code.mid(i, 1));
        ++i;
    }
    return out;
}

QString highlightJson(const QString &code, bool allowComments, const ThemePalette &p) {
    QString out;
    out.reserve(code.size() * 2);
    const int n = code.size();
    int i = 0;
    while (i < n) {
        if (out.size() > kMaxHtmlOutputChars)
            return {};
        const QChar c = code[i];
        if (allowComments && c == '/' && i + 1 < n && code[i + 1] == '/') {
            const int nl = code.indexOf('\n', i);
            const int end = nl >= 0 ? nl : n;
            out += spanColor(code.mid(i, end - i), p.muted, false, true);
            i = end;
            continue;
        }
        if (allowComments && c == '/' && i + 1 < n && code[i + 1] == '*') {
            const int close = code.indexOf(QStringLiteral("*/"), i + 2);
            const int end = close >= 0 ? close + 2 : n;
            out += spanColor(code.mid(i, end - i), p.muted, false, true);
            i = end;
            continue;
        }
        if (c == '"') {
            const int end = scanQuotedEnd(code, i, '"', true, true);
            int k = end;
            while (k < n && (code[k] == ' ' || code[k] == '\t'))
                ++k;
            const bool isKey = (k < n && code[k] == ':');
            out += spanColor(code.mid(i, end - i), isKey ? p.cyan : p.green);
            i = end;
            continue;
        }
        if (isIdentStart(c)) {
            int end = i + 1;
            while (end < n && isIdentChar(code[end]))
                ++end;
            const QString word = code.mid(i, end - i);
            if (word == QLatin1String("true") || word == QLatin1String("false") || word == QLatin1String("null"))
                out += spanColor(word, p.orange);
            else
                out += htmlEscape(word);
            i = end;
            continue;
        }
        if (c.isDigit() || (c == '-' && i + 1 < n && code[i + 1].isDigit())) {
            int end = (c == '-') ? i + 1 : i;
            end = scanNumberEnd(code, end);
            out += spanColor(code.mid(i, end - i), p.orange);
            i = end;
            continue;
        }
        out += htmlEscape(code.mid(i, 1));
        ++i;
    }
    return out;
}

QString highlightConfigLine(const QString &line, const QString &lang, const ThemePalette &p) {
    const int n = line.size();
    int i = 0;
    while (i < n && (line[i] == ' ' || line[i] == '\t'))
        ++i;
    const QString indent = line.left(i);
    const bool isIniOrHypr = (lang == QLatin1String("ini") || lang == QLatin1String("conf")
                              || lang == QLatin1String("cfg") || lang == QLatin1String("hypr")
                              || lang == QLatin1String("hyprlang"));
    if (i < n && (line[i] == '#' || (isIniOrHypr && line[i] == ';')))
        return htmlEscape(indent) + spanColor(line.mid(i), p.muted, false, true);

    if (i < n && line[i] == '[' && line.trimmed().endsWith(']'))
        return htmlEscape(indent) + spanColor(line.mid(i), p.yellow, true);

    QString out = htmlEscape(indent);
    // List bullet in YAML
    if ((lang == QLatin1String("yaml") || lang == QLatin1String("yml")) && i + 1 < n
        && line[i] == '-' && line[i + 1] == ' ') {
        out += spanColor(QStringLiteral("- "), p.magenta, true);
        i += 2;
    }

    // Check key = value or key: value at start of statement
    int keyEnd = -1;
    QString sep;
    for (int k = i; k < n; ++k) {
        const QChar c = line[k];
        if (c == '"' || c == '\'' || c == '#')
            break;
        if (c == '=' && (lang != QLatin1String("yaml") && lang != QLatin1String("yml"))) {
            keyEnd = k;
            sep = QStringLiteral("=");
            break;
        }
        if (c == ':' && (k + 1 >= n || line[k + 1] == ' ' || line[k + 1] == '\t')) {
            keyEnd = k;
            sep = QStringLiteral(":");
            break;
        }
    }
    if (keyEnd > i) {
        const QString keyPart = line.mid(i, keyEnd - i);
        out += spanColor(keyPart, keyPart.trimmed().startsWith('$') ? p.orange : p.cyan);
        out += htmlEscape(sep);
        i = keyEnd + 1;
    }

    while (i < n) {
        const QChar c = line[i];
        if ((c == '#' || (isIniOrHypr && c == ';')) && (i == 0 || line[i - 1].isSpace())) {
            out += spanColor(line.mid(i), p.muted, false, true);
            break;
        }
        if (c == '"' || c == '\'') {
            const int end = scanQuotedEnd(line, i, c, true, true);
            out += spanColor(line.mid(i, end - i), p.green);
            i = end;
            continue;
        }
        if (c == '$' && i + 1 < n && isIdentStart(line[i + 1])) {
            int end = i + 2;
            while (end < n && isIdentChar(line[end]))
                ++end;
            out += spanColor(line.mid(i, end - i), p.orange);
            i = end;
            continue;
        }
        if (isIdentStart(c)) {
            int end = i + 1;
            while (end < n && (isIdentChar(line[end]) || line[end] == '-'))
                ++end;
            const QString word = line.mid(i, end - i);
            const QString low = word.toLower();
            if (low == QLatin1String("true") || low == QLatin1String("false") || low == QLatin1String("null")
                || low == QLatin1String("yes") || low == QLatin1String("no")
                || low == QLatin1String("on") || low == QLatin1String("off")) {
                out += spanColor(word, p.orange);
            } else {
                out += htmlEscape(word);
            }
            i = end;
            continue;
        }
        if (c.isDigit()) {
            const int end = scanNumberEnd(line, i);
            out += spanColor(line.mid(i, end - i), p.orange);
            i = end;
            continue;
        }
        out += htmlEscape(line.mid(i, 1));
        ++i;
    }
    return out;
}

QString highlightConfig(const QString &code, const QString &lang, const ThemePalette &p) {
    const QStringList lines = code.split('\n');
    QStringList outLines;
    outLines.reserve(lines.size());
    int totalChars = 0;
    for (const QString &line : lines) {
        const QString hl = highlightConfigLine(line, lang, p);
        totalChars += hl.size() + 1;
        if (totalChars > kMaxHtmlOutputChars)
            return {};
        outLines << hl;
    }
    return outLines.join('\n');
}

QString highlightDiff(const QString &code, const ThemePalette &p) {
    const QStringList lines = code.split('\n');
    QStringList outLines;
    outLines.reserve(lines.size());
    int totalChars = 0;
    for (const QString &line : lines) {
        QString hl;
        if (line.startsWith(QStringLiteral("diff ")) || line.startsWith(QStringLiteral("index "))
            || line.startsWith(QStringLiteral("--- ")) || line.startsWith(QStringLiteral("+++ "))) {
            hl = spanColor(line, p.yellow, true);
        } else if (line.startsWith(QStringLiteral("@@"))) {
            hl = spanColor(line, p.cyan);
        } else if (line.startsWith('+')) {
            hl = spanColor(line, p.green);
        } else if (line.startsWith('-')) {
            hl = spanColor(line, p.red);
        } else {
            hl = htmlEscape(line);
        }
        totalChars += hl.size() + 1;
        if (totalChars > kMaxHtmlOutputChars)
            return {};
        outLines << hl;
    }
    return outLines.join('\n');
}

QString highlightMarkup(const QString &code, const ThemePalette &p) {
    QString out;
    out.reserve(code.size() * 2);
    const int n = code.size();
    int i = 0;
    while (i < n) {
        if (out.size() > kMaxHtmlOutputChars)
            return {};
        if (code.mid(i, 4) == QLatin1String("<!--")) {
            const int close = code.indexOf(QStringLiteral("-->"), i + 4);
            const int end = close >= 0 ? close + 3 : n;
            out += spanColor(code.mid(i, end - i), p.muted, false, true);
            i = end;
            continue;
        }
        if (code[i] == '<') {
            int j = i + 1;
            out += htmlEscape(QStringLiteral("<"));
            if (j < n && (code[j] == '/' || code[j] == '!')) {
                out += htmlEscape(code.mid(j, 1));
                ++j;
            }
            int tagStart = j;
            while (j < n && (code[j].isLetterOrNumber() || code[j] == '-' || code[j] == '_' || code[j] == ':'))
                ++j;
            if (j > tagStart)
                out += spanColor(code.mid(tagStart, j - tagStart), p.magenta, true);
            while (j < n) {
                if (code[j] == '>') {
                    out += htmlEscape(QStringLiteral(">"));
                    ++j;
                    break;
                }
                if (code[j] == '"' || code[j] == '\'') {
                    const int end = scanQuotedEnd(code, j, code[j], true, true);
                    out += spanColor(code.mid(j, end - j), p.green);
                    j = end;
                    continue;
                }
                if (isIdentStart(code[j])) {
                    int aEnd = j + 1;
                    while (aEnd < n && (isIdentChar(code[aEnd]) || code[aEnd] == '-' || code[aEnd] == ':'))
                        ++aEnd;
                    out += spanColor(code.mid(j, aEnd - j), p.cyan);
                    j = aEnd;
                    continue;
                }
                out += htmlEscape(code.mid(j, 1));
                ++j;
            }
            i = j;
            continue;
        }
        out += htmlEscape(code.mid(i, 1));
        ++i;
    }
    return out;
}

QString highlightCss(const QString &code, const ThemePalette &p) {
    QString out;
    out.reserve(code.size() * 2);
    const int n = code.size();
    int i = 0;
    int braceDepth = 0;
    while (i < n) {
        if (out.size() > kMaxHtmlOutputChars)
            return {};
        const QChar c = code[i];
        if (c == '/' && i + 1 < n && code[i + 1] == '*') {
            const int close = code.indexOf(QStringLiteral("*/"), i + 2);
            const int end = close >= 0 ? close + 2 : n;
            out += spanColor(code.mid(i, end - i), p.muted, false, true);
            i = end;
            continue;
        }
        if (c == '{') {
            ++braceDepth;
            out += htmlEscape(QStringLiteral("{"));
            ++i;
            continue;
        }
        if (c == '}') {
            braceDepth = std::max(0, braceDepth - 1);
            out += htmlEscape(QStringLiteral("}"));
            ++i;
            continue;
        }
        if (c == '"' || c == '\'') {
            const int end = scanQuotedEnd(code, i, c, true, true);
            out += spanColor(code.mid(i, end - i), p.green);
            i = end;
            continue;
        }
        if (c == '#' && i + 1 < n && code[i + 1].isLetterOrNumber()) {
            int end = i + 1;
            while (end < n && (code[end].isLetterOrNumber() || code[end] == '-' || code[end] == '_'))
                ++end;
            out += spanColor(code.mid(i, end - i), braceDepth > 0 ? p.orange : p.yellow);
            i = end;
            continue;
        }
        if (isIdentStart(c) || (c == '-' && i + 1 < n && code[i + 1].isLetter())) {
            int end = i + 1;
            while (end < n && (isIdentChar(code[end]) || code[end] == '-'))
                ++end;
            const QString word = code.mid(i, end - i);
            int k = end;
            while (k < n && (code[k] == ' ' || code[k] == '\t'))
                ++k;
            if (braceDepth > 0 && k < n && code[k] == ':')
                out += spanColor(word, p.cyan);
            else if (braceDepth == 0)
                out += spanColor(word, p.yellow);
            else
                out += htmlEscape(word);
            i = end;
            continue;
        }
        if (c.isDigit()) {
            const int end = scanNumberEnd(code, i);
            out += spanColor(code.mid(i, end - i), p.orange);
            i = end;
            continue;
        }
        out += htmlEscape(code.mid(i, 1));
        ++i;
    }
    return out;
}

QString highlightCodeTokens(const QString &code, const LangSpec &spec, const ThemePalette &p) {
    switch (spec.kind) {
    case LangKind::Shell:
        return highlightShell(code, p);
    case LangKind::Python:
        return highlightPython(code, p);
    case LangKind::CFamily:
        return highlightCFamily(code, spec.cSubKind, p);
    case LangKind::Sql:
        return highlightSql(code, p);
    case LangKind::Json:
        return highlightJson(code, false, p);
    case LangKind::Jsonc:
        return highlightJson(code, true, p);
    case LangKind::Config:
        return highlightConfig(code, spec.canonicalLabel, p);
    case LangKind::Diff:
        return highlightDiff(code, p);
    case LangKind::Markup:
        return highlightMarkup(code, p);
    case LangKind::Css:
        return highlightCss(code, p);
    case LangKind::Plain:
    default:
        return htmlEscape(code);
    }
}

QString renderCodeCard(const QString &code, const QString &rawLanguage, const ThemePalette &p,
                       bool *exceededOut = nullptr, int *cellsEmittedOut = nullptr) {
    QString effectiveLang = rawLanguage.trimmed();
    QString headerLang = effectiveLang;
    if (effectiveLang.isEmpty())
        effectiveLang = autoDetectUnlabeledLanguage(code);

    const LangSpec spec = classifyLanguage(effectiveLang);
    const QString highlighted = highlightCodeTokens(code, spec, p);
    if (!code.isEmpty() && highlighted.isEmpty()) {
        if (exceededOut)
            *exceededOut = true;
        return {};
    }

    int cellsEmitted = 1;
    QString out;
    out += QStringLiteral(
               "<table width=\"100%\" cellspacing=\"0\" cellpadding=\"0\" "
               "style=\"background-color:%1; border:1px solid %2; margin-top:6px; margin-bottom:8px;\">")
               .arg(p.codeBg, p.border);
    if (!headerLang.isEmpty()) {
        ++cellsEmitted;
        out += QStringLiteral(
                   "<tr><td style=\"padding:3px 10px; border-bottom:1px solid %1; "
                   "background-color:%2; color:%3; font-family:'%4'; font-size:%5px; font-weight:600;\">%6</td></tr>")
                   .arg(p.border, p.headerBg, p.headerMuted, p.monoFamily)
                   .arg(std::max(9, p.fontSize - 2))
                   .arg(htmlEscape(headerLang));
    }
    if (cellsEmittedOut)
        *cellsEmittedOut = cellsEmitted;
    out += QStringLiteral(
               "<tr><td style=\"padding:8px 10px;\">"
               "<pre style=\"margin:0; font-family:'%1'; font-size:%2px; white-space:pre-wrap; color:%3;\">%4</pre>"
               "</td></tr></table>")
               .arg(p.monoFamily)
               .arg(std::max(9, p.fontSize - 1))
               .arg(p.foreground, highlighted);
    if (out.size() > kMaxHtmlOutputChars) {
        if (exceededOut)
            *exceededOut = true;
        return {};
    }
    return out;
}

// ---------------- Inline Markdown Parser (linear O(n) single pass) ----------------

struct InlineBudget {
    int opsLeft = 4000000;
    bool exhausted = false;
};

bool isWordBoundaryFlank(const QString &s, int idx, int len) {
    const bool leftAlnum = (idx > 0 && s[idx - 1].isLetterOrNumber());
    const bool rightAlnum = (idx + len < s.size() && s[idx + len].isLetterOrNumber());
    return !(leftAlnum && rightAlnum);
}

QString renderInline(const QString &text, const ThemePalette &p, InlineBudget *budget, int depth = 0) {
    if (budget && budget->exhausted)
        return {};
    if (depth > 8)
        return htmlEscape(text);

    QString out;
    out.reserve(text.size() + 32);
    const int n = text.size();
    int i = 0;

    // F91: Precompute maximal backtick runs + unescaped close brackets outside code spans once in O(n).
    QHash<int, int> backtickRunLenAt;
    QHash<int, QVector<int>> backtickRunsByLen;
    const bool hasBacktick = text.contains('`');
    if (hasBacktick) {
        int j = 0;
        while (j < n) {
            if (text[j] == '`') {
                int runLen = 1;
                while (j + runLen < n && text[j + runLen] == '`')
                    ++runLen;
                backtickRunLenAt.insert(j, runLen);
                backtickRunsByLen[runLen].append(j);
                j += runLen;
            } else {
                ++j;
            }
        }
    }
    QVector<int> validCloseBrackets;
    QVector<int> newlinePositions;
    QHash<int, int> matchingCloseParen;
    if (text.contains('[') || text.contains('\n') || text.contains('(')) {
        QVector<int> parenStack;
        int scan = 0;
        while (scan < n) {
            const QChar sc = text[scan];
            if (sc == '\n') {
                newlinePositions.append(scan);
                ++scan;
                continue;
            }
            if (sc == '\\' && scan + 1 < n) {
                scan += 2;
                continue;
            }
            if (sc == '`' && hasBacktick) {
                const int tlen = backtickRunLenAt.value(scan, 1);
                const auto runIt = backtickRunsByLen.constFind(tlen);
                if (runIt != backtickRunsByLen.constEnd()) {
                    const auto closeIt = std::upper_bound(runIt->cbegin(), runIt->cend(), scan);
                    if (closeIt != runIt->cend()) {
                        const int closeEnd = *closeIt + tlen;
                        for (int nl = scan; nl < closeEnd; ++nl) {
                            if (text[nl] == '\n')
                                newlinePositions.append(nl);
                        }
                        scan = closeEnd;
                        continue;
                    }
                }
                scan += tlen;
                continue;
            }
            if (sc == ']')
                validCloseBrackets.append(scan);
            else if (sc == '(')
                parenStack.push_back(scan);
            else if (sc == ')' && !parenStack.isEmpty())
                matchingCloseParen.insert(parenStack.takeLast(), scan);
            ++scan;
        }
    }
    int failBracketUntil = -1;
    bool noMoreStrike = false;
    quint32 exhaustedEmphMask = 0;

    while (i < n) {
        if (budget) {
            if (--budget->opsLeft <= 0 || out.size() > kMaxHtmlOutputChars) {
                budget->exhausted = true;
                return {};
            }
        }
        const QChar c = text[i];

        // Backslash escape of ASCII punctuation
        if (c == '\\' && i + 1 < n && text[i + 1].isPunct()) {
            out += htmlEscape(text.mid(i + 1, 1));
            i += 2;
            continue;
        }

        // Inline code span (`...`, ``...``, etc.) - O(log k) binary search lookup
        if (c == '`') {
            const int tickCount = backtickRunLenAt.value(i, 1);
            const auto runIt = backtickRunsByLen.constFind(tickCount);
            if (runIt != backtickRunsByLen.constEnd()) {
                const QVector<int> &positions = runIt.value();
                const auto closeIt = std::upper_bound(positions.cbegin(), positions.cend(), i);
                if (closeIt != positions.cend()) {
                    const int close = *closeIt;
                    const int after = close + tickCount;
                    QString inner = text.mid(i + tickCount, close - (i + tickCount));
                    if (inner.size() >= 2 && inner.startsWith(' ') && inner.endsWith(' ')
                        && !inner.trimmed().isEmpty()) {
                        inner = inner.mid(1, inner.size() - 2);
                    }
                    out += QStringLiteral(
                               "<code style=\"background-color:%1; color:%2; font-family:'%3';\">&nbsp;%4&nbsp;</code>")
                               .arg(p.codeBg, p.codeCyan, p.monoFamily, htmlEscape(inner));
                    i = after;
                    continue;
                }
            }
            out += htmlEscape(QString(tickCount, '`'));
            i += tickCount;
            continue;
        }

        // Markdown image ![alt](url) -> NEVER emit <img>, render safe text
        if (c == '!' && i + 1 < n && text[i + 1] == '[' && i + 1 > failBracketUntil) {
            const auto brIt = std::upper_bound(validCloseBrackets.cbegin(), validCloseBrackets.cend(), i + 1);
            const int closeBr = (brIt != validCloseBrackets.cend()) ? *brIt : -1;
            if (closeBr < 0) {
                failBracketUntil = std::max(failBracketUntil, n);
            } else if (closeBr + 1 < n && text[closeBr + 1] == '(') {
                const int u = matchingCloseParen.value(closeBr + 1, -1);
                if (u > closeBr + 1) {
                    const QString alt = text.mid(i + 2, closeBr - (i + 2)).trimmed();
                    const QString label = alt.isEmpty()
                        ? QObject::tr("[image]")
                        : QObject::tr("[image: %1]").arg(alt);
                    out += spanColor(label, p.muted, false, true);
                    i = u + 1;
                    continue;
                }
            }
        }

        // Markdown link [label](url) -> O(log k) bracket + O(1) paren lookup
        if (c == '[' && i > failBracketUntil) {
            const auto nlIt = std::upper_bound(newlinePositions.cbegin(), newlinePositions.cend(), i);
            const int lineEnd = (nlIt != newlinePositions.cend()) ? *nlIt : n;
            const auto brIt = std::upper_bound(validCloseBrackets.cbegin(), validCloseBrackets.cend(), i);
            const int closeBr = (brIt != validCloseBrackets.cend() && *brIt < lineEnd) ? *brIt : -1;
            if (closeBr < 0) {
                failBracketUntil = std::max(failBracketUntil, lineEnd);
            } else if (closeBr + 1 < n && text[closeBr + 1] == '(') {
                const int u = matchingCloseParen.value(closeBr + 1, -1);
                if (u > closeBr + 1) {
                    const QString labelRaw = text.mid(i + 1, closeBr - (i + 1));
                    QString urlRaw = text.mid(closeBr + 2, u - (closeBr + 2)).trimmed();
                    if (urlRaw.startsWith('<') && urlRaw.endsWith('>') && urlRaw.size() >= 2)
                        urlRaw = urlRaw.mid(1, urlRaw.size() - 2);
                    const QString labelHtml = renderInline(labelRaw, p, budget, depth + 1);
                    if (budget && budget->exhausted)
                        return {};
                    if (isSafeExternalUrl(urlRaw)) {
                        out += QStringLiteral(
                                   "<a href=\"%1\" style=\"color:%2; text-decoration:underline;\">%3</a>")
                                   .arg(htmlEscape(urlRaw), p.blue, labelHtml);
                    } else {
                        out += labelHtml;
                        if (!urlRaw.isEmpty())
                            out += QStringLiteral(" (%1)").arg(htmlEscape(urlRaw));
                    }
                    i = u + 1;
                    continue;
                }
            }
        }

        // Strikethrough ~~...~~
        if (c == '~' && i + 1 < n && text[i + 1] == '~' && !noMoreStrike) {
            const int close = text.indexOf(QStringLiteral("~~"), i + 2);
            if (close > i + 2) {
                const QString inner = renderInline(text.mid(i + 2, close - (i + 2)), p, budget, depth + 1);
                if (budget && budget->exhausted)
                    return {};
                out += QStringLiteral("<span style=\"text-decoration:line-through; color:%1;\">%2</span>")
                           .arg(p.muted, inner);
                i = close + 2;
                continue;
            }
            if (close < 0)
                noMoreStrike = true;
        }

        // Bold/Italic: *** / ** / * and ___ / __ / _
        if (c == '*' || c == '_') {
            int run = 1;
            while (i + run < n && text[i + run] == c && run < 3)
                ++run;
            if (c == '_' && !isWordBoundaryFlank(text, i, run)) {
                out += htmlEscape(text.mid(i, run));
                i += run;
                continue;
            }
            const quint32 emphBit = 1u << ((c == '_' ? 3 : 0) + (run - 1));
            if ((exhaustedEmphMask & emphBit) == 0) {
                const QString marker(run, c);
                int searchFrom = i + run;
                int close = -1;
                bool sawCandidate = true;
                while (searchFrom < n) {
                    if (budget && --budget->opsLeft <= 0) {
                        budget->exhausted = true;
                        return {};
                    }
                    const int cand = text.indexOf(marker, searchFrom);
                    if (cand < 0) {
                        sawCandidate = false;
                        break;
                    }
                    if (cand == i + run) {
                        searchFrom = cand + 1;
                        continue;
                    }
                    if (c == '_' && !isWordBoundaryFlank(text, cand, run)) {
                        searchFrom = cand + 1;
                        continue;
                    }
                    close = cand;
                    break;
                }
                if (close > i + run) {
                    const QString inner = renderInline(text.mid(i + run, close - (i + run)), p, budget, depth + 1);
                    if (budget && budget->exhausted)
                        return {};
                    if (run == 3)
                        out += QStringLiteral("<b><i>%1</i></b>").arg(inner);
                    else if (run == 2)
                        out += QStringLiteral("<b>%1</b>").arg(inner);
                    else
                        out += QStringLiteral("<i>%1</i>").arg(inner);
                    i = close + run;
                    continue;
                }
                if (!sawCandidate)
                    exhaustedEmphMask |= emphBit;
            } else {
                out += htmlEscape(text.mid(i, run));
                i += run;
                continue;
            }
        }

        out += htmlEscape(text.mid(i, 1));
        ++i;
    }

    return out;
}

// ---------------- Block Markdown Parser (linear O(n)) ----------------

bool isHorizontalRule(const QString &trimmed) {
    if (trimmed.size() < 3)
        return false;
    const QChar ch = trimmed[0];
    if (ch != '-' && ch != '*' && ch != '_')
        return false;
    int count = 0;
    for (const QChar c : trimmed) {
        if (c == ch)
            ++count;
        else if (c != ' ' && c != '\t')
            return false;
    }
    return count >= 3;
}

bool parseFenceOpen(const QString &line, QChar *fenceCharOut, int *fenceLenOut, QString *langOut) {
    int i = 0;
    while (i < line.size() && i < 3 && line[i] == ' ')
        ++i;
    if (i >= line.size())
        return false;
    const QChar fc = line[i];
    if (fc != '`' && fc != '~')
        return false;
    int len = 0;
    while (i + len < line.size() && line[i + len] == fc)
        ++len;
    if (len < 3)
        return false;
    const QString info = line.mid(i + len).trimmed();
    if (fc == '`' && info.contains('`'))
        return false;
    QString lang;
    if (!info.isEmpty()) {
        int sp = 0;
        while (sp < info.size() && !info[sp].isSpace())
            ++sp;
        lang = info.left(sp);
    }
    *fenceCharOut = fc;
    *fenceLenOut = len;
    *langOut = lang;
    return true;
}

bool isFenceClose(const QString &line, QChar fenceChar, int minLen) {
    int i = 0;
    while (i < line.size() && i < 3 && line[i] == ' ')
        ++i;
    int len = 0;
    while (i + len < line.size() && line[i + len] == fenceChar)
        ++len;
    if (len < minLen)
        return false;
    for (int k = i + len; k < line.size(); ++k) {
        if (!line[k].isSpace())
            return false;
    }
    return true;
}

bool parseAtxHeading(const QString &line, int *levelOut, QString *textOut) {
    int i = 0;
    while (i < line.size() && i < 3 && line[i] == ' ')
        ++i;
    int lvl = 0;
    while (i + lvl < line.size() && line[i + lvl] == '#' && lvl < 7)
        ++lvl;
    if (lvl < 1 || lvl > 6)
        return false;
    if (i + lvl < line.size() && !line[i + lvl].isSpace())
        return false;
    QString title = line.mid(i + lvl).trimmed();
    // Strip optional closing # sequence
    while (title.endsWith('#')) {
        const int prevIdx = title.size() - 2;
        if (prevIdx >= 0 && !title[prevIdx].isSpace() && title[prevIdx] != '#')
            break;
        title.chop(1);
    }
    title = title.trimmed();
    *levelOut = lvl;
    *textOut = title;
    return true;
}

struct ListLineInfo {
    bool isList = false;
    bool ordered = false;
    int indent = 0;
    bool hasCheckbox = false;
    bool checked = false;
    QString text;
};

ListLineInfo parseListLine(const QString &line) {
    ListLineInfo info;
    int indent = 0;
    while (indent < line.size() && line[indent] == ' ')
        ++indent;
    if (indent >= line.size())
        return info;
    if (line[indent] == '-' || line[indent] == '*' || line[indent] == '+') {
        if (indent + 1 < line.size() && (line[indent + 1] == ' ' || line[indent + 1] == '\t')) {
            info.isList = true;
            info.ordered = false;
            info.indent = indent;
            info.text = line.mid(indent + 2).trimmed();
        }
    } else if (line[indent].isDigit()) {
        int d = indent;
        while (d < line.size() && line[d].isDigit() && d - indent < 9)
            ++d;
        if (d < line.size() && (line[d] == '.' || line[d] == ')') && d + 1 < line.size()
            && (line[d + 1] == ' ' || line[d + 1] == '\t')) {
            info.isList = true;
            info.ordered = true;
            info.indent = indent;
            info.text = line.mid(d + 2).trimmed();
        }
    }
    if (info.isList && info.text.size() >= 4 && info.text[0] == '['
        && (info.text[1] == ' ' || info.text[1] == 'x' || info.text[1] == 'X')
        && info.text[2] == ']' && info.text[3].isSpace()) {
        info.hasCheckbox = true;
        info.checked = (info.text[1] == 'x' || info.text[1] == 'X');
        info.text = info.text.mid(4).trimmed();
    }
    return info;
}

QStringList splitTableRow(const QString &line) {
    QString s = line.trimmed();
    if (s.startsWith('|'))
        s.remove(0, 1);
    if (s.endsWith('|') && !(s.size() >= 2 && s[s.size() - 2] == '\\'))
        s.chop(1);

    QStringList cells;
    QString cur;
    for (int i = 0; i < s.size(); ++i) {
        if (s[i] == '\\' && i + 1 < s.size() && s[i + 1] == '|') {
            cur += '|';
            ++i;
            continue;
        }
        if (s[i] == '|') {
            cells << cur.trimmed();
            cur.clear();
            continue;
        }
        cur += s[i];
    }
    cells << cur.trimmed();
    return cells;
}

bool parseTableDelimiterRow(const QString &line, QStringList *alignsOut) {
    if (!line.contains('|') && !line.contains('-'))
        return false;
    const QStringList cells = splitTableRow(line);
    if (cells.isEmpty())
        return false;
    QStringList aligns;
    for (const QString &c : cells) {
        if (c.isEmpty())
            return false;
        const bool leftColon = c.startsWith(':');
        const bool rightColon = c.endsWith(':');
        int dashes = 0;
        for (int i = 0; i < c.size(); ++i) {
            if (c[i] == '-') {
                ++dashes;
            } else if (c[i] == ':' && ((i == 0) || (i == c.size() - 1))) {
                continue;
            } else {
                return false;
            }
        }
        if (dashes < 1)
            return false;
        if (leftColon && rightColon)
            aligns << QStringLiteral("center");
        else if (rightColon)
            aligns << QStringLiteral("right");
        else
            aligns << QStringLiteral("left");
    }
    *alignsOut = aligns;
    return true;
}

QString rootDivStyle(const ThemePalette &p) {
    QString style = QStringLiteral("color:%1; font-family:'%2'; font-size:%3px;")
                        .arg(p.foreground, p.fontFamily)
                        .arg(p.fontSize);
    if (!p.explicitBodyBg.isEmpty())
        style += QStringLiteral(" background-color:%1; padding:4px 6px;").arg(p.explicitBodyBg);
    return style;
}

QString renderPlainFallbackHtml(const QString &normalized, const QString &noticeText, const ThemePalette &p) {
    const QString snippet = htmlEscape(normalized.left(kMaxPreviewSnippetChars));
    return QStringLiteral(
               "<div style=\"%1\">"
               "<p style=\"color:%2; font-weight:600;\">%3</p>"
               "<pre style=\"margin:0; font-family:'%4'; white-space:pre-wrap;\">%5</pre></div>")
        .arg(rootDivStyle(p), p.bodyYellow, htmlEscape(noticeText), p.monoFamily, snippet);
}

} // namespace

QString detectLanguageFromFilename(const QString &filenameOrSlug) {
    QString s = filenameOrSlug.trimmed();
    if (s.startsWith(QStringLiteral("skill:")))
        s = s.mid(6);
    else if (s.startsWith(QStringLiteral("asset:")))
        s = s.mid(6);
    else if (s.startsWith(QStringLiteral("corpus:")))
        s = s.mid(7);

    const QFileInfo fi(s);
    const QString base = fi.fileName().toLower();
    if (base == QLatin1String("pkgbuild"))
        return QStringLiteral("bash");
    if (base == QLatin1String("bashrc") || base == QLatin1String("zshrc")
        || base == QLatin1String(".bashrc") || base == QLatin1String(".zshrc")) {
        return QStringLiteral("bash");
    }
    if (base == QLatin1String("cargo.lock"))
        return QStringLiteral("toml");

    const QString ext = fi.suffix().toLower();
    if (ext == QLatin1String("sh") || ext == QLatin1String("bash")
        || ext == QLatin1String("zsh") || ext == QLatin1String("install")) {
        return QStringLiteral("bash");
    }
    if (ext == QLatin1String("py") || ext == QLatin1String("pyi"))
        return QStringLiteral("python");
    if (ext == QLatin1String("c"))
        return QStringLiteral("c");
    if (ext == QLatin1String("cpp") || ext == QLatin1String("cc") || ext == QLatin1String("cxx")
        || ext == QLatin1String("h") || ext == QLatin1String("hpp") || ext == QLatin1String("hh")
        || ext == QLatin1String("hxx")) {
        return QStringLiteral("cpp");
    }
    if (ext == QLatin1String("qml"))
        return QStringLiteral("qml");
    if (ext == QLatin1String("js") || ext == QLatin1String("mjs") || ext == QLatin1String("cjs"))
        return QStringLiteral("js");
    if (ext == QLatin1String("ts") || ext == QLatin1String("tsx") || ext == QLatin1String("mts"))
        return QStringLiteral("ts");
    if (ext == QLatin1String("go"))
        return QStringLiteral("go");
    if (ext == QLatin1String("rs"))
        return QStringLiteral("rust");
    if (ext == QLatin1String("sql"))
        return QStringLiteral("sql");
    if (ext == QLatin1String("json"))
        return QStringLiteral("json");
    if (ext == QLatin1String("jsonc"))
        return QStringLiteral("jsonc");
    if (ext == QLatin1String("yaml") || ext == QLatin1String("yml"))
        return QStringLiteral("yaml");
    if (ext == QLatin1String("toml"))
        return QStringLiteral("toml");
    if (ext == QLatin1String("ini") || ext == QLatin1String("cfg") || ext == QLatin1String("conf")
        || ext == QLatin1String("env") || ext == QLatin1String("service")
        || ext == QLatin1String("timer") || ext == QLatin1String("desktop")) {
        return ext == QLatin1String("conf") && s.toLower().contains(QStringLiteral("hypr"))
            ? QStringLiteral("hypr")
            : QStringLiteral("ini");
    }
    if (ext == QLatin1String("diff") || ext == QLatin1String("patch"))
        return QStringLiteral("diff");
    if (ext == QLatin1String("html") || ext == QLatin1String("htm"))
        return QStringLiteral("html");
    if (ext == QLatin1String("xml") || ext == QLatin1String("svg")
        || ext == QLatin1String("qrc") || ext == QLatin1String("ui")) {
        return QStringLiteral("xml");
    }
    if (ext == QLatin1String("css") || ext == QLatin1String("qss"))
        return QStringLiteral("css");
    return {};
}

QString renderCodeBlockToHtml(const QString &code, const QString &language, const QVariantMap &palette) {
    const ThemePalette p = resolvePalette(palette);
    const ThemePalette codePal = makeCodePalette(p, palette);
    QString normalized = code;
    normalized.replace(QStringLiteral("\r\n"), QStringLiteral("\n"));
    normalized.replace('\r', '\n');

    const QString notice = QObject::tr(
        "Output exceeded 512 KiB; showing up to 65,536 UTF-16 code units as plain text.");

    if (normalized.size() > kMaxMarkdownChars || normalized.toUtf8().size() > kMaxMarkdownChars)
        return renderPlainFallbackHtml(normalized, notice, p);

    bool exceeded = false;
    const QString card = renderCodeCard(normalized, language, codePal, &exceeded);
    if (exceeded || card.size() > kMaxHtmlOutputChars)
        return renderPlainFallbackHtml(normalized, notice, p);

    const QString finalHtml = QStringLiteral("<div style=\"%1\">%2</div>")
        .arg(rootDivStyle(p), card);
    if (finalHtml.size() > kMaxHtmlOutputChars)
        return renderPlainFallbackHtml(normalized, notice, p);
    return finalHtml;
}

QString renderMarkdownToHtml(const QString &source, const QVariantMap &palette) {
    const ThemePalette p = resolvePalette(palette);
    const ThemePalette codePal = makeCodePalette(p, palette);
    const ThemePalette headerPal = makeHeaderPalette(p, palette);
    QString normalized = source;
    normalized.replace(QStringLiteral("\r\n"), QStringLiteral("\n"));
    normalized.replace('\r', '\n');

    const QString notice = QObject::tr(
        "Markdown input exceeded 512 KiB or rendering complexity limits; showing up to 65,536 UTF-16 code units as plain text.");

    if (normalized.size() > kMaxMarkdownChars || normalized.toUtf8().size() > kMaxMarkdownChars)
        return renderPlainFallbackHtml(normalized, notice, p);

    const QStringList lines = normalized.split('\n');
    const int total = lines.size();
    QString body;
    body.reserve(std::min<qsizetype>(normalized.size() * 2 + 128, kMaxHtmlOutputChars));
    InlineBudget budget;
    int totalTableCells = 0;

    auto limitHit = [&]() {
        return budget.exhausted || body.size() > kMaxHtmlOutputChars || totalTableCells > kMaxTableCells;
    };

    int idx = 0;
    while (idx < total) {
        if (limitHit())
            return renderPlainFallbackHtml(normalized, notice, p);

        const QString &line = lines[idx];
        const QString trimmed = line.trimmed();

        if (trimmed.isEmpty()) {
            ++idx;
            continue;
        }

        // 1. Fenced code blocks (``` or ~~~)
        QChar fenceChar;
        int fenceLen = 0;
        QString fenceLang;
        if (parseFenceOpen(line, &fenceChar, &fenceLen, &fenceLang)) {
            ++idx;
            QStringList codeLines;
            while (idx < total && !isFenceClose(lines[idx], fenceChar, fenceLen)) {
                codeLines << lines[idx];
                ++idx;
            }
            if (idx < total)
                ++idx; // consume closing fence
            bool cardExceeded = false;
            int cardCells = 0;
            body += renderCodeCard(codeLines.join('\n'), fenceLang, codePal, &cardExceeded, &cardCells);
            totalTableCells += cardCells;
            if (cardExceeded || limitHit())
                return renderPlainFallbackHtml(normalized, notice, p);
            continue;
        }

        // 2. ATX Heading (# .. ######)
        int hLevel = 0;
        QString hText;
        if (parseAtxHeading(line, &hLevel, &hText)) {
            static const int kDelta[] = {7, 5, 3, 2, 1, 0};
            const int px = p.fontSize + kDelta[std::clamp(hLevel - 1, 0, 5)];
            const QString inlineTitle = renderInline(hText, p, &budget);
            if (limitHit())
                return renderPlainFallbackHtml(normalized, notice, p);
            if (hLevel <= 2) {
                ++totalTableCells;
                if (limitHit())
                    return renderPlainFallbackHtml(normalized, notice, p);
                body += QStringLiteral(
                            "<table width=\"100%\" cellspacing=\"0\" cellpadding=\"0\" "
                            "style=\"margin-top:10px; margin-bottom:6px;\">"
                            "<tr><td style=\"padding-bottom:3px; border-bottom:1px solid %1; "
                            "font-size:%2px; font-weight:600; color:%3;\">%4</td></tr></table>")
                            .arg(p.border)
                            .arg(px)
                            .arg(p.foreground, inlineTitle);
            } else {
                body += QStringLiteral(
                            "<p style=\"margin-top:8px; margin-bottom:4px; font-size:%1px; font-weight:600; color:%2;\">%3</p>")
                            .arg(px)
                            .arg(p.foreground, inlineTitle);
            }
            ++idx;
            continue;
        }

        // 3. GFM Pipe Table (header + delimiter row + 0+ body rows)
        if (idx + 1 < total && line.contains('|')) {
            QStringList aligns;
            if (parseTableDelimiterRow(lines[idx + 1], &aligns)) {
                const QStringList headers = splitTableRow(line);
                if (!headers.isEmpty() && headers.size() == aligns.size()) {
                    if (headers.size() > kMaxTableColumns || aligns.size() > kMaxTableColumns)
                        return renderPlainFallbackHtml(normalized, notice, p);
                    totalTableCells += headers.size();
                    if (totalTableCells > kMaxTableCells)
                        return renderPlainFallbackHtml(normalized, notice, p);
                    body += QStringLiteral(
                                "<table cellspacing=\"0\" cellpadding=\"5\" "
                                "style=\"border-collapse:collapse; border:1px solid %1; margin-top:6px; margin-bottom:8px;\">"
                                "<thead><tr>")
                                .arg(p.border);
                    for (int c = 0; c < headers.size(); ++c) {
                        const QString hCell = renderInline(headers[c], headerPal, &budget);
                        if (limitHit())
                            return renderPlainFallbackHtml(normalized, notice, p);
                        body += QStringLiteral(
                                    "<th align=\"%1\" style=\"border:1px solid %2; background-color:%3; "
                                    "font-weight:600; color:%4;\">%5</th>")
                                    .arg(aligns[c], p.border, p.headerBg, headerPal.foreground, hCell);
                    }
                    body += QStringLiteral("</tr></thead><tbody>");
                    idx += 2;
                    while (idx < total) {
                        if (limitHit())
                            return renderPlainFallbackHtml(normalized, notice, p);
                        const QString rowTrim = lines[idx].trimmed();
                        if (rowTrim.isEmpty() || !lines[idx].contains('|'))
                            break;
                        QChar fc;
                        int fl = 0;
                        QString flang;
                        if (parseFenceOpen(lines[idx], &fc, &fl, &flang))
                            break;
                        const QStringList rowCells = splitTableRow(lines[idx]);
                        totalTableCells += aligns.size();
                        if (totalTableCells > kMaxTableCells)
                            return renderPlainFallbackHtml(normalized, notice, p);
                        body += QStringLiteral("<tr>");
                        for (int c = 0; c < aligns.size(); ++c) {
                            const QString cellText = c < rowCells.size() ? rowCells[c] : QString();
                            const QString bCell = renderInline(cellText, p, &budget);
                            if (limitHit())
                                return renderPlainFallbackHtml(normalized, notice, p);
                            body += QStringLiteral("<td align=\"%1\" style=\"border:1px solid %2; color:%3;\">%4</td>")
                                        .arg(aligns[c], p.border, p.foreground, bCell);
                        }
                        body += QStringLiteral("</tr>");
                        ++idx;
                    }
                    body += QStringLiteral("</tbody></table>");
                    continue;
                }
            }
        }

        // 4. Horizontal Rule (---, ***, ___)
        if (isHorizontalRule(trimmed)) {
            ++totalTableCells;
            if (limitHit())
                return renderPlainFallbackHtml(normalized, notice, p);
            body += QStringLiteral(
                        "<table width=\"100%\" cellspacing=\"0\" cellpadding=\"0\" "
                        "style=\"margin-top:8px; margin-bottom:8px;\">"
                        "<tr><td height=\"1\" style=\"background-color:%1;\"></td></tr></table>")
                        .arg(p.border);
            ++idx;
            continue;
        }

        // 5. Blockquote (> ...)
        if (trimmed.startsWith('>')) {
            QStringList qLines;
            while (idx < total) {
                const QString t = lines[idx].trimmed();
                if (!t.startsWith('>'))
                    break;
                QString qText = t.mid(1);
                if (qText.startsWith(' '))
                    qText.remove(0, 1);
                qLines << qText;
                ++idx;
            }
            const ThemePalette qPal = makeQuotePalette(p);
            QString qHtml;
            for (int qi = 0; qi < qLines.size(); ++qi) {
                if (qi > 0)
                    qHtml += QStringLiteral("<br/>");
                qHtml += renderInline(qLines[qi], qPal, &budget);
                if (budget.exhausted || body.size() + qHtml.size() > kMaxHtmlOutputChars)
                    return renderPlainFallbackHtml(normalized, notice, p);
            }
            totalTableCells += 2;
            if (limitHit())
                return renderPlainFallbackHtml(normalized, notice, p);
            body += QStringLiteral(
                        "<table width=\"100%\" cellspacing=\"0\" cellpadding=\"0\" "
                        "style=\"margin-top:4px; margin-bottom:6px;\">"
                        "<tr><td width=\"3\" style=\"background-color:%1;\"></td>"
                        "<td style=\"padding:5px 10px; background-color:%2; color:%3;\">%4</td></tr></table>")
                        .arg(p.accent, p.quoteBg, qPal.muted, qHtml);
            continue;
        }

        // 6. Lists (unordered, ordered, nested, GFM task checkboxes)
        const ListLineInfo firstLi = parseListLine(line);
        if (firstLi.isList) {
            struct OpenList {
                int indent = 0;
                bool ordered = false;
            };
            QVector<OpenList> stack;
            auto openTag = [](bool ordered) {
                return ordered
                    ? QStringLiteral("<ol style=\"margin-top:3px; margin-bottom:4px;\">")
                    : QStringLiteral("<ul style=\"margin-top:3px; margin-bottom:4px;\">");
            };
            auto closeTag = [](bool ordered) {
                return ordered ? QStringLiteral("</ol>") : QStringLiteral("</ul>");
            };

            stack.append({firstLi.indent, firstLi.ordered});
            body += openTag(firstLi.ordered);

            while (idx < total) {
                if (limitHit())
                    return renderPlainFallbackHtml(normalized, notice, p);
                const ListLineInfo li = parseListLine(lines[idx]);
                if (!li.isList)
                    break;
                while (stack.size() > 1 && li.indent < stack.last().indent) {
                    body += closeTag(stack.last().ordered);
                    stack.pop_back();
                }
                if (li.indent > stack.last().indent) {
                    stack.append({li.indent, li.ordered});
                    body += openTag(li.ordered);
                } else if (li.ordered != stack.last().ordered) {
                    body += closeTag(stack.last().ordered);
                    stack.last().ordered = li.ordered;
                    body += openTag(li.ordered);
                }

                const QString liHtml = renderInline(li.text, p, &budget);
                if (limitHit())
                    return renderPlainFallbackHtml(normalized, notice, p);
                if (li.hasCheckbox) {
                    const QString box = li.checked
                        ? QStringLiteral("<span style=\"color:%1; font-weight:600;\">&#9745;</span> ").arg(p.bodyGreen)
                        : QStringLiteral("<span style=\"color:%1;\">&#9744;</span> ").arg(p.muted);
                    body += QStringLiteral("<li style=\"list-style-type:none;\">%1</li>").arg(box + liHtml);
                } else {
                    body += QStringLiteral("<li>%1</li>").arg(liHtml);
                }
                ++idx;
            }
            while (!stack.isEmpty()) {
                body += closeTag(stack.last().ordered);
                stack.pop_back();
            }
            continue;
        }

        // 7. Paragraph (consume consecutive plain lines until blank or block starter)
        QStringList paraLines;
        while (idx < total) {
            const QString &pl = lines[idx];
            const QString pt = pl.trimmed();
            if (pt.isEmpty())
                break;
            if (!paraLines.isEmpty()) {
                QChar fc;
                int fl = 0;
                QString flang;
                int hl = 0;
                QString ht;
                if (parseFenceOpen(pl, &fc, &fl, &flang)
                    || parseAtxHeading(pl, &hl, &ht)
                    || isHorizontalRule(pt)
                    || pt.startsWith('>')
                    || parseListLine(pl).isList) {
                    break;
                }
                if (idx + 1 < total && pl.contains('|')) {
                    QStringList dummyAligns;
                    if (parseTableDelimiterRow(lines[idx + 1], &dummyAligns))
                        break;
                }
            }
            paraLines << pl;
            ++idx;
        }

        QString paraHtml;
        bool prevHardBreak = false;
        for (int pi = 0; pi < paraLines.size(); ++pi) {
            QString pl = paraLines[pi];
            const bool curHardBreak = pl.endsWith(QStringLiteral("  ")) || pl.endsWith('\\');
            if (pl.endsWith('\\'))
                pl.chop(1);
            if (pi > 0)
                paraHtml += prevHardBreak ? QStringLiteral("<br/>") : QStringLiteral(" ");
            paraHtml += renderInline(pl.trimmed(), p, &budget);
            if (budget.exhausted || body.size() + paraHtml.size() > kMaxHtmlOutputChars)
                return renderPlainFallbackHtml(normalized, notice, p);
            prevHardBreak = curHardBreak;
        }
        body += QStringLiteral("<p style=\"margin-top:0px; margin-bottom:6px; line-height:1.36;\">%1</p>").arg(paraHtml);
    }

    if (limitHit())
        return renderPlainFallbackHtml(normalized, notice, p);

    const QString finalHtml = QStringLiteral("<div style=\"%1\">%2</div>")
        .arg(rootDivStyle(p), body);
    if (finalHtml.size() > kMaxHtmlOutputChars)
        return renderPlainFallbackHtml(normalized, notice, p);
    return finalHtml;
}
