import QtQuick
import QtQuick.Layouts
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

BarWidget {
  id: root
  moduleName: "io.github.techluddite.opinionated"
  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  property bool popupOpen: false
  property bool checking: false
  property bool autoRefreshOnStart: true
  property string overallHealth: "healthy"
  property string checkedAt: ""
  property int autoCheckMinutes: 0
  property int pendingAutoCheckMinutes: -1
  property var packs: []
  property var skillDrift: ({})
  property string lastError: ""
  property var remoteCache: ({})
  property bool lastRunWasRemoteCheck: false

  readonly property string helperScript: decodeURIComponent(Qt.resolvedUrl("backend/status.py").toString().replace(/^file:\/\//, ""))
  readonly property var validPackIdRe: /^[a-z0-9][a-z0-9-]{0,127}$/
  readonly property var validTabs: ["upstream", "local", "maintenance", "audit", "drift"]
  readonly property var healthRank: ({
    "healthy": 0,
    "skills-drift": 1,
    "rebuild-needed": 2,
    "update-available": 3,
    "incomplete-install": 4,
    "degraded": 5
  })

  function close() { popupOpen = false }

  function sanitizePlain(text) {
    return String(text || "").replace(/[<>]/g, "").replace(/[\r\n\t]+/g, " ").trim().slice(0, 140)
  }

  function healthLabel(health) {
    if (health === "healthy") return strings.t("status.healthy")
    if (health === "skills-drift") return strings.t("status.skillsDrift")
    if (health === "update-available") return strings.t("status.updateAvailable")
    if (health === "rebuild-needed") return strings.t("status.rebuildNeeded")
    if (health === "incomplete-install") return strings.t("status.incompleteInstall")
    return strings.t("status.degraded")
  }

  function healthColor(health) {
    if (health === "skills-drift" || health === "update-available" || health === "rebuild-needed") return Commons.Color.accent
    if (health === "incomplete-install" || health === "degraded") return Commons.Color.urgent
    return Commons.Color.popups.text
  }

  function refreshStatus(checkUpstream) {
    if (statusProc.running) return
    root.checking = true
    root.lastError = ""
    root.lastRunWasRemoteCheck = Boolean(checkUpstream)
    statusProc.buf = ""
    statusProc.command = checkUpstream
      ? ["python3", root.helperScript, "--check-upstream"]
      : ["python3", root.helperScript]
    statusProc.running = true
  }

  function flushPendingInterval() {
    if (statusProc.running || root.pendingAutoCheckMinutes < 0) return
    var nextMins = root.pendingAutoCheckMinutes
    root.pendingAutoCheckMinutes = -1
    root.setAutoCheckMinutes(nextMins)
  }

  function setAutoCheckMinutes(minutes) {
    var targetMins = Number(minutes)
    if (statusProc.running) {
      root.pendingAutoCheckMinutes = targetMins
      return
    }
    root.pendingAutoCheckMinutes = -1
    root.checking = true
    root.lastRunWasRemoteCheck = false
    statusProc.buf = ""
    statusProc.command = ["python3", root.helperScript, "--set-interval", String(targetMins)]
    statusProc.running = true
  }

  function launchApp(packId) {
    if (launchProc.running) return
    var cmd = ["opinionated"]
    if (packId && root.validPackIdRe.test(String(packId))) {
      cmd = ["opinionated", "--pack", String(packId)]
    }
    launchProc.command = cmd
    launchProc.running = true
    root.popupOpen = false
  }

  function launchTab(tabName) {
    if (launchProc.running) return
    var t = String(tabName || "")
    if (root.validTabs.indexOf(t) === -1) return
    launchProc.command = ["opinionated", "--tab", t]
    launchProc.running = true
    root.popupOpen = false
  }

  Translations { id: strings; directory: Qt.resolvedUrl("i18n") }

  Process {
    id: statusProc
    property string buf: ""
    stdout: SplitParser {
      onRead: function(line) { statusProc.buf += line + "\n" }
    }
    onExited: function(exitCode) {
      root.checking = false
      if (exitCode !== 0) {
        root.lastError = strings.t("error.checkFailed")
        Qt.callLater(function() { root.flushPendingInterval() })
        return
      }
      try {
        var data = JSON.parse(statusProc.buf.trim())
        root.checkedAt = root.sanitizePlain(data.checkedAt || "")
        if (root.pendingAutoCheckMinutes < 0) {
          root.autoCheckMinutes = Number(data.autoCheckMinutes || 0)
        }
        if (data.error) {
          root.lastError = root.sanitizePlain(data.error)
        }
        var rawPacks = Array.isArray(data.packs) ? data.packs : []
        var nextCache = Object.assign({}, root.remoteCache)
        var merged = []
        var worst = root.sanitizePlain(data.overallHealth || "healthy")
        if (!(worst in root.healthRank)) worst = "healthy"
        if (rawPacks.length > 0 && !data.error) worst = "healthy"

        for (var i = 0; i < rawPacks.length; ++i) {
          var p = Object.assign({}, rawPacks[i])
          var pid = String(p.id || "")
          var isLaunchable = (p.launchable !== false) && root.validPackIdRe.test(pid)
          var upSha = String(p.upstreamSha || "")
          var built = String(p.builtCommit || "")
          var curRepo = String(p.repoCommit || "")
          var upRepo = String(p.upstreamRepo || "")
          var locState = String(p.localUpdateState || (p.updateState === "rebuild-needed" ? "rebuild-needed" : "unchecked"))
          var remState = String(p.remoteUpdateState || "unchecked")
          if (root.lastRunWasRemoteCheck) {
            if (isLaunchable) {
              nextCache[pid] = {
                remoteUpdateState: remState,
                remoteCommit: String(p.remoteCommit || ""),
                repoCommit: curRepo,
                upstreamRepo: upRepo,
                remoteError: (remState === "check-failed") ? String(p.updateError || "") : "",
                upstreamSha: upSha,
                builtCommit: built
              }
            } else if (pid !== "" && nextCache[pid]) {
              delete nextCache[pid]
            }
          } else if (isLaunchable && nextCache[pid]) {
            var cached = nextCache[pid]
            if (cached.upstreamSha === upSha && cached.builtCommit === built && String(cached.upstreamRepo || "") === upRepo) {
              var cachedRem = String(cached.remoteUpdateState || "unchecked")
              var cachedRemoteCommit = String(cached.remoteCommit || "")
              if ((cachedRem === "update-available" || cachedRem === "up-to-date") && cachedRemoteCommit !== "") {
                if (locState === "rebuild-needed") {
                  if (curRepo !== "") {
                    cachedRem = (cachedRemoteCommit !== curRepo) ? "update-available" : "up-to-date"
                  }
                } else if ((built !== "" && cachedRemoteCommit !== built) || (curRepo !== "" && cachedRemoteCommit !== curRepo)) {
                  cachedRem = "update-available"
                } else if (built === "" && curRepo === "") {
                  cachedRem = "unknown"
                } else {
                  cachedRem = "up-to-date"
                }
              }
              if (remState === "unchecked" && cachedRem !== "unchecked") {
                remState = cachedRem
                p.remoteUpdateState = cachedRem
                p.remoteCommit = cachedRemoteCommit
                if (!p.updateError && cached.remoteError) p.updateError = cached.remoteError
              }
              if (remState === "update-available") {
                p.updateState = "update-available"
              } else if (locState === "rebuild-needed") {
                p.updateState = "rebuild-needed"
              } else if (remState !== "unchecked") {
                p.updateState = remState
              }
              if (p.health === "healthy" || p.health === "rebuild-needed" || p.health === "update-available") {
                if (p.updateState === "update-available" || p.updateState === "rebuild-needed") {
                  p.health = p.updateState
                } else {
                  p.health = "healthy"
                }
              }
            } else {
              delete nextCache[pid]
            }
          }
          var h = String(p.health || "healthy")
          if ((root.healthRank[h] || 0) > (root.healthRank[worst] || 0)) {
            worst = h
          }
          merged.push(p)
        }
        root.remoteCache = nextCache
        root.skillDrift = (data.skillDrift && typeof data.skillDrift === "object") ? data.skillDrift : ({})
        if (Number(root.skillDrift.totalChanges || 0) > 0 && worst === "healthy") {
          worst = "skills-drift"
        }
        root.overallHealth = root.sanitizePlain(worst)
        root.packs = merged
      } catch (e) {
        root.lastError = strings.t("error.badPayload")
      }
      Qt.callLater(function() { root.flushPendingInterval() })
    }
  }

  Process {
    id: launchProc
  }

  // Opt-in periodic upstream check; disabled (running: false) by default.
  Timer {
    id: optInTimer
    interval: Math.max(60000, root.autoCheckMinutes * 60000)
    running: root.autoCheckMinutes > 0
    repeat: true
    onTriggered: root.refreshStatus(true)
  }

  Component.onCompleted: Qt.callLater(function() { if (root.autoRefreshOnStart) root.refreshStatus(false) })

  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: "󰆼"
    active: root.overallHealth === "incomplete-install" || root.overallHealth === "degraded"
    foreground: (root.overallHealth === "skills-drift" || root.overallHealth === "update-available" || root.overallHealth === "rebuild-needed")
      ? Commons.Color.accent
      : ((root.overallHealth === "incomplete-install" || root.overallHealth === "degraded")
        ? Commons.Color.urgent
        : (root.bar ? root.bar.barForeground : Commons.Color.foreground))
    tooltipText: root.sanitizePlain(
      strings.t("tooltip.prefix") + " · " + root.healthLabel(root.overallHealth)
      + (root.packs.length > 0 ? " (" + root.packs.length + ")" : "")
    )
    onPressed: function(mouseButton) {
      if (mouseButton === Qt.RightButton) {
        root.refreshStatus(false)
      } else {
        root.popupOpen = !root.popupOpen
        if (root.popupOpen) root.refreshStatus(false)
      }
    }
  }

  KeyboardPanel {
    id: popup
    anchorItem: root
    bar: root.bar
    owner: root
    open: root.popupOpen
    focusTarget: column
    contentWidth: popup.fittedContentWidth(Style.space(500))
    contentHeight: popup.fittedContentHeight(column.implicitHeight)

    Column {
      id: column
      width: parent.width
      spacing: Style.space(8)
      focus: true
      Keys.onEscapePressed: root.close()

      // Header row
      RowLayout {
        width: parent.width
        spacing: Style.space(8)

        Text {
          Layout.fillWidth: true
          Layout.minimumWidth: 0
          Layout.preferredWidth: 1
          elide: Text.ElideRight
          textFormat: Text.PlainText
          text: strings.t("title")
          color: Commons.Color.popups.text
          font.family: Style.font.family
          font.pixelSize: Style.font.subtitle
          font.bold: true
        }

        Text {
          Layout.fillWidth: false
          Layout.alignment: Qt.AlignVCenter
          Layout.maximumWidth: Math.round(column.width * 0.48)
          elide: Text.ElideRight
          horizontalAlignment: Text.AlignRight
          textFormat: Text.PlainText
          text: root.checking ? strings.t("status.checking") : root.healthLabel(root.overallHealth)
          color: root.healthColor(root.overallHealth)
          font.family: Style.font.family
          font.pixelSize: Style.font.caption
          font.bold: true
        }
      }

      Text {
        visible: root.lastError !== ""
        width: parent.width
        wrapMode: Text.WrapAtWordBoundaryOrAnywhere
        textFormat: Text.PlainText
        text: root.lastError
        color: Commons.Color.urgent
        font.family: Style.font.family
        font.pixelSize: Style.font.caption
      }

      // Clickable external skill drift banner
      Rectangle {
        visible: Number(root.skillDrift.totalChanges || 0) > 0
        width: parent.width
        implicitHeight: driftBannerCol.implicitHeight + Style.space(12)
        height: implicitHeight
        radius: Math.min(4, Style.cornerRadius)
        color: Qt.rgba(Commons.Color.accent.r, Commons.Color.accent.g, Commons.Color.accent.b, 0.14)
        border.width: 1
        border.color: Commons.Color.accent

        ColumnLayout {
          id: driftBannerCol
          anchors.left: parent.left
          anchors.right: parent.right
          anchors.top: parent.top
          anchors.margins: Style.space(6)
          spacing: Style.space(2)

          Text {
            Layout.fillWidth: true
            Layout.minimumWidth: 0
            wrapMode: Text.Wrap
            textFormat: Text.PlainText
            text: strings.t("drift.banner").arg(Commons.I18n.formatNumber(Number(root.skillDrift.totalChanges || 0)))
            color: Commons.Color.accent
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
            font.bold: true
          }

          Text {
            visible: Number(root.skillDrift.overrideReviews || 0) > 0
            Layout.fillWidth: true
            Layout.minimumWidth: 0
            wrapMode: Text.Wrap
            textFormat: Text.PlainText
            text: strings.t("drift.overrideReviews").arg(Commons.I18n.formatNumber(Number(root.skillDrift.overrideReviews || 0)))
            color: Commons.Color.popups.text
            opacity: 0.85
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
          }
        }

        MouseArea {
          anchors.fill: parent
          cursorShape: Qt.PointingHandCursor
          onClicked: root.launchTab("drift")
        }
      }

      // Scrollable per-pack status list
      Flickable {
        visible: root.packs.length > 0
        width: column.width
        height: Math.min(packListCol.implicitHeight, Style.space(300))
        contentWidth: width
        contentHeight: packListCol.implicitHeight
        boundsBehavior: Flickable.StopAtBounds
        clip: true

        Column {
          id: packListCol
          width: parent.width
          spacing: Style.space(6)

          Repeater {
            model: root.packs
            delegate: Rectangle {
              required property var modelData
              width: packListCol.width
              implicitHeight: packCol.implicitHeight + Style.space(16)
              height: implicitHeight
              clip: true
              radius: Math.min(4, Style.cornerRadius)
              color: "transparent"
              border.width: 1
              border.color: Qt.rgba(Commons.Color.popups.text.r, Commons.Color.popups.text.g, Commons.Color.popups.text.b, 0.16)

              ColumnLayout {
                id: packCol
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.margins: Style.space(8)
                spacing: Style.space(3)

                RowLayout {
                  Layout.fillWidth: true
                  spacing: Style.space(8)

                  Text {
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    Layout.preferredWidth: 1
                    Layout.alignment: Qt.AlignTop
                    wrapMode: Text.WrapAtWordBoundaryOrAnywhere
                    textFormat: Text.PlainText
                    text: String(modelData.name || modelData.id || "")
                    color: Commons.Color.popups.text
                    font.family: Style.font.family
                    font.pixelSize: Style.font.body
                    font.bold: true
                  }
                  Text {
                    Layout.fillWidth: false
                    Layout.alignment: Qt.AlignTop
                    Layout.maximumWidth: Math.round(packCol.width * 0.42)
                    wrapMode: Text.Wrap
                    horizontalAlignment: Text.AlignRight
                    textFormat: Text.PlainText
                    text: root.healthLabel(String(modelData.health || "healthy"))
                    color: root.healthColor(String(modelData.health || "healthy"))
                    font.family: Style.font.family
                    font.pixelSize: Style.font.caption
                  }
                }

                Text {
                  Layout.fillWidth: true
                  Layout.minimumWidth: 0
                  wrapMode: Text.Wrap
                  textFormat: Text.PlainText
                  text: strings.t("pack.summary")
                    .arg(Commons.I18n.formatNumber(Number(modelData.corpusCount || 0)))
                    .arg(Commons.I18n.formatNumber(Number(modelData.localActive || 0)))
                    .arg(Commons.I18n.formatNumber(Number(modelData.routersInstalled || 0)))
                    .arg(Commons.I18n.formatNumber(Number(modelData.routersExpected || 0)))
                  color: Commons.Color.popups.text
                  opacity: 0.78
                  font.family: Style.font.family
                  font.pixelSize: Style.font.caption
                }

                Text {
                  visible: Boolean(modelData.upstreamSha)
                  Layout.fillWidth: true
                  Layout.minimumWidth: 0
                  wrapMode: Text.WrapAtWordBoundaryOrAnywhere
                  textFormat: Text.PlainText
                  text: "SHA " + String(modelData.upstreamSha || "")
                    + (modelData.updateState && modelData.updateState !== "unchecked" ? " · " + String(modelData.updateState) : "")
                  color: Commons.Color.popups.text
                  opacity: 0.65
                  font.family: Style.font.family
                  font.pixelSize: Style.font.caption
                }
              }

              MouseArea {
                anchors.fill: parent
                enabled: (modelData.launchable !== false) && root.validPackIdRe.test(String(modelData.id || ""))
                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: root.launchApp(modelData.id)
              }
            }
          }
        }
      }

      Text {
        visible: root.packs.length === 0
        width: parent.width
        wrapMode: Text.Wrap
        textFormat: Text.PlainText
        text: strings.t("empty")
        color: Commons.Color.popups.text
        opacity: 0.7
        font.family: Style.font.family
        font.pixelSize: Style.font.caption
      }

      // Opt-in auto-check interval selector
      Flow {
        width: parent.width
        spacing: Style.space(6)

        Text {
          height: autoCheckRepeater.count > 0 && autoCheckRepeater.itemAt(0) ? autoCheckRepeater.itemAt(0).implicitHeight : implicitHeight
          verticalAlignment: Text.AlignVCenter
          textFormat: Text.PlainText
          text: strings.t("autoCheck.label")
          color: Commons.Color.popups.text
          opacity: 0.78
          font.family: Style.font.family
          font.pixelSize: Style.font.caption
        }

        Repeater {
          id: autoCheckRepeater
          model: [
            { mins: 0, label: strings.t("autoCheck.off") },
            { mins: 30, label: "30m" },
            { mins: 360, label: "6h" },
            { mins: 1440, label: "24h" }
          ]
          delegate: Button {
            required property var modelData
            readonly property int activeAutoCheckMinutes: root.pendingAutoCheckMinutes >= 0
              ? root.pendingAutoCheckMinutes
              : root.autoCheckMinutes
            text: modelData.label
            foreground: activeAutoCheckMinutes === modelData.mins ? Commons.Color.accent : Commons.Color.popups.text
            bordered: activeAutoCheckMinutes === modelData.mins
            onClicked: root.setAutoCheckMinutes(modelData.mins)
          }
        }
      }

      // Footer action buttons
      Flow {
        width: parent.width
        spacing: Style.space(8)

        Button {
          text: root.checking ? strings.t("status.checking") : strings.t("action.checkUpdates")
          foreground: Commons.Color.popups.text
          bordered: true
          enabled: !root.checking
          onClicked: root.refreshStatus(true)
        }

        Button {
          text: strings.t("action.openApp")
          foreground: Commons.Color.accent
          bordered: true
          onClicked: root.launchApp("")
        }
      }
    }
  }
}
