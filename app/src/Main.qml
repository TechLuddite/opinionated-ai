import QtQuick
import QtQuick.Controls
import QtQuick.Controls.Material
import QtQuick.Layouts
import QtQuick.Templates as T

ApplicationWindow {
    id: win
    width: 1120
    height: 720
    minimumWidth: 620
    minimumHeight: 480
    visible: true
    title: qsTr("Opinionated AI")
    color: theme.background
    font.family: theme.fontFamily
    font.pixelSize: win.px(12)

    Material.theme: theme.light ? Material.Light : Material.Dark
    Material.accent: theme.accent
    Material.background: theme.background
    Material.foreground: theme.foreground

    function px(base) { return Math.max(9, Math.round(base * theme.textScale)) }

    readonly property bool rightToLeft: Qt.application.layoutDirection === Qt.RightToLeft
    readonly property bool compactWidth: win.width < 840
    readonly property color surfaceColor: theme.colors.lighter_background || theme.background
    readonly property color borderColor: theme.colors.selection || theme.foreground
    readonly property color subtleBorder: Qt.rgba(win.borderColor.r, win.borderColor.g, win.borderColor.b, theme.light ? 0.35 : 0.48)
    readonly property color selectedRowBg: Qt.rgba(theme.accent.r, theme.accent.g, theme.accent.b, theme.light ? 0.14 : 0.16)
    readonly property color hoverRowBg: Qt.rgba(theme.foreground.r, theme.foreground.g, theme.foreground.b, theme.light ? 0.05 : 0.06)
    readonly property color mutedColor: Qt.rgba(theme.foreground.r, theme.foreground.g, theme.foreground.b, theme.light ? 0.60 : 0.64)
    readonly property color dangerColor: theme.colors.red || "#e06c75"
    readonly property color warnColor: theme.colors.yellow || "#e5c07b"
    readonly property color okColor: theme.colors.green || theme.accent
    readonly property color infoColor: theme.colors.cyan || theme.colors.blue || theme.accent

    property bool upstreamRendered: true
    property bool localBodyPreviewMode: false

    readonly property var markdownPalette: ({
        "background": theme.background,
        "surface": win.surfaceColor,
        "foreground": theme.foreground,
        "muted": theme.colors.muted || win.mutedColor,
        "accent": theme.accent,
        "border": win.borderColor,
        "red": theme.colors.red || "#f7768e",
        "green": theme.colors.green || "#9ece6a",
        "yellow": theme.colors.yellow || "#e0af68",
        "orange": theme.colors.orange || "#ff9e64",
        "blue": theme.colors.blue || "#7aa2f7",
        "magenta": theme.colors.magenta || "#bb9af7",
        "cyan": theme.colors.cyan || "#7dcfff",
        "light": theme.light,
        "fontFamily": theme.fontFamily,
        "monoFamily": "monospace",
        "fontSize": win.px(11)
    })

    function openSafeExternalLink(link) {
        if (typeof link === "string" && /^https?:\/\//i.test(link))
            Qt.openUrlExternally(link)
    }

    // 0 = Upstream (RO), 1 = Local (RW), 2 = Maintenance & Packs, 3 = Skills Audit, 4 = Memory
    property int mode: initialTab === "local" ? 1 : (initialTab === "maintenance" ? 2 : ((initialTab === "audit" || initialTab === "drift") ? 3 : (initialTab === "memory" ? 4 : 0)))
    property bool compactDetailOpen: false
    property int draftReturnMode: -1

    // Agent Memory Audit & Reader UI state
    property int memorySubTab: 0
    property string memoryFilter: "all"
    property string memoryAgentFilter: "all"
    property string memorySearch: ""
    property int selectedMemoryIdx: 0
    property var stagedPurgePaths: []
    property string promoteMemoryEntryId: ""
    property string promoteMemoryTitle: ""
    property bool promoteMemoryHasHighLint: false
    property bool promoteAllowSensitive: false
    property string promoteKind: "logbook"

    readonly property bool memoryPurgePlanMatches: {
        var plan = backend.memoryPurgePlan || ({})
        if (plan.plan_sha256 === undefined || plan.apply)
            return false
        var staged = (win.stagedPurgePaths || []).slice().sort()
        var items = plan.items || []
        var planned = []
        for (var i = 0; i < items.length; ++i)
            planned.push(String(items[i].entry_path || ""))
        planned.sort()
        if (staged.length === 0 || staged.length !== planned.length)
            return false
        for (var j = 0; j < staged.length; ++j) {
            if (staged[j] !== planned[j])
                return false
        }
        return true
    }

    // Skills Audit & Observed Mirror UI state
    property int auditSubTab: initialTab === "drift" ? 1 : 0
    property string auditTierFilter: "all"
    property string auditSearch: ""
    property int selectedAuditSkillIdx: 0
    property int selectedDriftIdx: 0
    property int selectedDriftFileIdx: 0
    property string auditCleanupPackId: ""
    property bool auditCleanupIncludeOsStock: false
    property string auditCleanupMode: "displace"
    property string importSkillPath: ""
    property string importSkillTier: ""
    property string importSkillName: ""
    property bool importIncludeOsStock: false
    property bool importAllowScoutFindings: false
    property string pendingAuditConfirmAction: ""
    property string pendingAuditConfirmTitle: ""
    property string pendingAuditConfirmBody: ""
    property string pendingCleanupPackId: ""
    property bool pendingCleanupIncludeOsStock: false
    property string pendingCleanupMode: "displace"

    readonly property bool cleanupPlanMatches: backend.cleanupPlan.pack_id !== undefined
        && !backend.cleanupPlan.apply
        && backend.cleanupPlan.pack_id === (win.auditCleanupPackId === "" ? "*" : win.auditCleanupPackId)
        && !!backend.cleanupPlan.include_os_stock === win.auditCleanupIncludeOsStock
        && (backend.cleanupPlan.mode || "displace") === win.auditCleanupMode

    onModeChanged: {
        if (win.mode === 3 && backend.auditReport.summary === undefined && !backend.auditBusy && !backend.busy)
            backend.runSkillAudit()
        else if (win.mode === 4 && backend.memoryReport.summary === undefined && !backend.auditBusy && !backend.busy)
            backend.runMemoryAudit()
    }

    // Local editor form state
    property bool localEditingNew: false
    property bool localIdExplicit: false
    property string editOriginalId: ""
    property bool editOriginalActive: true
    property string editOriginalDbIdentity: ""
    property string editOriginalUpdatedAt: ""
    property string editOriginalDigest: ""
    property string editPackId: ""
    property string editUpstreamDb: ""
    property string editLocalDb: ""
    readonly property bool localEditorActive: win.localEditingNew || win.editOriginalId !== ""
    readonly property bool localSelectionMatchesEditor: !win.localEditingNew && win.editOriginalId !== "" && backend.selectedLocalId === win.editOriginalId
    property string editId: ""
    property string editKind: "override"
    property string editTitle: ""
    property string editSummary: ""
    property string editBody: ""
    property string editTags: ""
    property string editSupersedes: ""
    property string editSourceSlug: ""
    property string editSourceType: ""
    property string editOriginalSourceSlug: ""
    property string editOriginalSourceType: ""
    property string editRelation: ""
    property bool savingLocal: false
    property bool editDirty: false
    onEditDirtyChanged: backend.editorDirty = win.editDirty
    property var pendingDiscardAction: null
    property var pendingDiscardCancel: null
    property string deleteConfirmId: ""
    property string deleteConfirmPackId: ""
    property string deleteConfirmUpstreamDb: ""
    property string deleteConfirmLocalDb: ""
    property string deleteConfirmDbIdentity: ""
    property string deleteConfirmUpdatedAt: ""
    property string deleteConfirmDigest: ""

    readonly property bool typing: helpPopup.opened
        || addPackDialog.opened
        || newPackDialog.opened
        || importSkillDialog.opened
        || promoteMemoryDialog.opened
        || auditConfirmDialog.opened
        || deleteConfirmDialog.opened
        || maintConfirmDialog.opened
        || confirmDiscardDialog.opened
        || (activeFocusItem instanceof TextInput)
        || (activeFocusItem instanceof TextEdit)

    onClosing: function(close) {
        if (win.editDirty) {
            close.accepted = false
            win.guardDirty(function() { Qt.quit() })
        }
    }

    property string pendingMaintAction: ""
    property string pendingMaintTitle: ""
    property string pendingMaintBody: ""
    property string pendingRemovePackId: ""
    property var pendingRemovePackSnapshot: ({})

    function askMaintConfirm(actionKey, titleText, bodyText, packId) {
        pendingMaintAction = actionKey
        pendingMaintTitle = titleText
        pendingMaintBody = bodyText
        pendingRemovePackId = packId || ""
        pendingRemovePackSnapshot = (actionKey === "remove-pack" && pendingRemovePackId !== "")
            ? backend.packSnapshotForConfirm(pendingRemovePackId)
            : ({})
        maintConfirmDialog.open()
    }

    function runConfirmedMaintAction() {
        var act = pendingMaintAction
        var pid = pendingRemovePackId
        var snap = pendingRemovePackSnapshot
        pendingMaintAction = ""
        pendingRemovePackId = ""
        pendingRemovePackSnapshot = ({})
        if (act === "rebuild")
            backend.runApplyUpdate(false)
        else if (act === "pull-rebuild")
            backend.runApplyUpdate(true)
        else if (act === "discover")
            backend.runDiscoverSave()
        else if (act === "install-routers")
            backend.runReinstallRouters()
        else if (act === "remove-pack" && pid !== "")
            backend.removePack(pid, snap)
    }

    // Unified Opinionated AI button: strictly centered horizontally and vertically on every page.
    component UiBtn: Button {
        id: ctrl
        property bool accentFill: false
        property bool subtle: false
        property bool destructive: false
        property bool compact: false

        implicitHeight: Math.max(compact ? 26 : 30, Math.round((compact ? 24 : 28) * theme.textScale))
        topPadding: 0
        bottomPadding: 0
        leftPadding: compact ? 8 : 11
        rightPadding: compact ? 8 : 11
        topInset: 0
        bottomInset: 0
        leftInset: 0
        rightInset: 0
        hoverEnabled: true

        background: Rectangle {
            radius: Math.min(ctrl.compact ? 4 : 6, theme.radius)
            color: {
                if (!ctrl.enabled)
                    return Qt.rgba(theme.foreground.r, theme.foreground.g, theme.foreground.b, 0.05)
                if (ctrl.accentFill)
                    return ctrl.down ? Qt.darker(theme.accent, 1.12)
                        : (ctrl.hovered ? Qt.lighter(theme.accent, 1.07) : theme.accent)
                if (ctrl.subtle)
                    return ctrl.down ? Qt.rgba(theme.foreground.r, theme.foreground.g, theme.foreground.b, 0.12)
                        : (ctrl.hovered ? win.hoverRowBg : "transparent")
                return ctrl.down ? Qt.rgba(theme.foreground.r, theme.foreground.g, theme.foreground.b, 0.12)
                    : (ctrl.hovered ? Qt.rgba(theme.foreground.r, theme.foreground.g, theme.foreground.b, 0.07) : win.surfaceColor)
            }
            border.width: (ctrl.accentFill || ctrl.subtle) ? 0 : 1
            border.color: ctrl.destructive ? win.dangerColor : win.subtleBorder
        }

        contentItem: Label {
            text: ctrl.text
            textFormat: Text.PlainText
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
            font.family: theme.fontFamily
            font.pixelSize: ctrl.compact ? win.px(11) : win.px(12)
            font.weight: ctrl.accentFill ? Font.DemiBold : Font.Normal
            font.letterSpacing: 0.2
            color: {
                if (!ctrl.enabled)
                    return win.mutedColor
                if (ctrl.accentFill)
                    return theme.accentForeground
                if (ctrl.destructive)
                    return win.dangerColor
                return theme.foreground
            }
            opacity: ctrl.enabled ? 1.0 : 0.65
        }
    }

    component UiField: T.TextField {
        id: fieldCtrl
        implicitWidth: Math.max(120, contentWidth + leftPadding + rightPadding)
        implicitHeight: Math.max(28, Math.round(26 * theme.textScale))
        topPadding: 4
        bottomPadding: 4
        leftPadding: 10
        rightPadding: 10
        topInset: 0
        bottomInset: 0
        leftInset: 0
        rightInset: 0
        verticalAlignment: TextInput.AlignVCenter
        selectByMouse: true
        font.family: theme.fontFamily
        font.pixelSize: win.px(11)
        color: fieldCtrl.enabled ? theme.foreground : win.mutedColor
        selectionColor: theme.accent
        selectedTextColor: theme.accentForeground
        placeholderTextColor: fieldCtrl.enabled
            ? win.mutedColor
            : Qt.rgba(win.mutedColor.r, win.mutedColor.g, win.mutedColor.b, 0.55)
        opacity: fieldCtrl.enabled ? 1.0 : 0.72
        background: Rectangle {
            radius: Math.min(5, theme.radius)
            color: !fieldCtrl.enabled
                ? Qt.rgba(theme.foreground.r, theme.foreground.g, theme.foreground.b, 0.02)
                : (fieldCtrl.readOnly
                    ? Qt.rgba(theme.foreground.r, theme.foreground.g, theme.foreground.b, 0.05)
                    : win.surfaceColor)
            border.width: (fieldCtrl.enabled && fieldCtrl.activeFocus) ? 2 : 1
            border.color: (fieldCtrl.enabled && fieldCtrl.activeFocus) ? theme.accent : win.subtleBorder
        }

        Text {
            x: fieldCtrl.leftPadding
            y: fieldCtrl.topPadding
            width: Math.max(0, fieldCtrl.width - fieldCtrl.leftPadding - fieldCtrl.rightPadding)
            height: Math.max(0, fieldCtrl.height - fieldCtrl.topPadding - fieldCtrl.bottomPadding)
            text: fieldCtrl.placeholderText
            font: fieldCtrl.font
            color: fieldCtrl.placeholderTextColor
            horizontalAlignment: fieldCtrl.effectiveHorizontalAlignment
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
            visible: !fieldCtrl.length && !fieldCtrl.preeditText && fieldCtrl.placeholderText.length > 0
        }
    }

    component UiCombo: ComboBox {
        id: comboCtrl
        implicitHeight: Math.max(28, Math.round(26 * theme.textScale))
        padding: 4
        topPadding: 3
        bottomPadding: 3
        leftPadding: 10 + (!comboCtrl.mirrored || !comboCtrl.indicator || !comboCtrl.indicator.visible ? 0 : comboCtrl.indicator.width + 4)
        rightPadding: 10 + (comboCtrl.mirrored || !comboCtrl.indicator || !comboCtrl.indicator.visible ? 0 : comboCtrl.indicator.width + 4)
        topInset: 0
        bottomInset: 0
        leftInset: 0
        rightInset: 0
        font.family: theme.fontFamily
        font.pixelSize: win.px(11)
        opacity: comboCtrl.enabled ? 1.0 : 0.72
        contentItem: Text {
            text: comboCtrl.displayText
            font: comboCtrl.font
            color: comboCtrl.enabled ? theme.foreground : win.mutedColor
            verticalAlignment: Text.AlignVCenter
            horizontalAlignment: Text.AlignLeft
            elide: Text.ElideRight
        }
        background: Rectangle {
            radius: Math.min(5, theme.radius)
            color: comboCtrl.enabled
                ? win.surfaceColor
                : Qt.rgba(theme.foreground.r, theme.foreground.g, theme.foreground.b, 0.02)
            border.width: (comboCtrl.enabled && comboCtrl.activeFocus) ? 2 : 1
            border.color: (comboCtrl.enabled && comboCtrl.activeFocus) ? theme.accent : win.subtleBorder
        }
    }

    component UiWheelScroll: WheelHandler {
        id: wheelHandler
        required property Flickable targetFlickable
        property real wheelStepPx: 140
        property real touchpadScale: 2.8
        property real flickDecel: 2200
        property real maxVelocity: 5500

        acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
        target: null

        property real _emaVelocity: 0
        property double _lastMs: 0

        function _applyFlickSettings() {
            if (!targetFlickable)
                return
            targetFlickable.flickDeceleration = flickDecel
            targetFlickable.maximumFlickVelocity = maxVelocity
            targetFlickable.boundsBehavior = Flickable.StopAtBounds
        }

        Component.onCompleted: _applyFlickSettings()
        onTargetFlickableChanged: _applyFlickSettings()

        property Timer _coastTimer: Timer {
            id: coastTimer
            interval: 45
            repeat: false
            onTriggered: {
                const fl = wheelHandler.targetFlickable
                if (!fl || fl.contentHeight <= fl.height)
                    return
                const vel = wheelHandler._emaVelocity
                wheelHandler._emaVelocity = 0
                if (Math.abs(vel) < 160)
                    return
                const clamped = Math.max(-wheelHandler.maxVelocity, Math.min(wheelHandler.maxVelocity, vel * 0.95))
                fl.flick(0, clamped)
            }
        }

        onWheel: function(event) {
            const fl = targetFlickable
            if (!fl || fl.contentHeight <= fl.height) {
                event.accepted = false
                return
            }
            fl.flickDeceleration = flickDecel
            fl.maximumFlickVelocity = maxVelocity
            fl.boundsBehavior = Flickable.StopAtBounds

            const now = Date.now()
            const dtMs = _lastMs > 0 ? (now - _lastMs) : 16
            _lastMs = now

            const minY = fl.originY
            const maxY = fl.originY + Math.max(0, fl.contentHeight - fl.height)

            if (event.pixelDelta.y !== 0) {
                fl.cancelFlick()
                const delta = event.pixelDelta.y * touchpadScale
                const nextY = Math.max(minY, Math.min(maxY, fl.contentY - delta))
                fl.contentY = nextY

                const clampedDt = Math.max(4, Math.min(80, dtMs))
                const instVel = (delta / clampedDt) * 1000.0
                if (dtMs > 120 || (_emaVelocity !== 0 && ((_emaVelocity > 0) !== (instVel > 0))))
                    _emaVelocity = instVel
                else
                    _emaVelocity = _emaVelocity * 0.55 + instVel * 0.45

                if ((_emaVelocity < 0 && fl.contentY >= maxY - 0.5)
                    || (_emaVelocity > 0 && fl.contentY <= minY + 0.5)) {
                    _emaVelocity = 0
                    coastTimer.stop()
                } else {
                    coastTimer.restart()
                }
                event.accepted = true
                return
            }

            if (event.angleDelta.y !== 0) {
                coastTimer.stop()
                _emaVelocity = 0
                const notches = event.angleDelta.y / 120.0
                const dir = notches > 0 ? 1 : -1
                const stepDist = Math.abs(notches) * wheelStepPx * theme.textScale
                // In Flickable, verticalVelocity > 0 means contentY is increasing (scrolling down),
                // whereas flick(0, yVel) uses negative yVel to increase contentY.
                const curFlickVel = fl.flicking ? -fl.verticalVelocity : 0
                const sameDir = (curFlickVel * dir) > 0
                const baseSq = sameDir ? (curFlickVel * curFlickVel) : 0
                const nextSpeed = Math.min(maxVelocity, Math.sqrt(baseSq + 2.0 * flickDecel * stepDist))
                if ((dir < 0 && fl.contentY >= maxY - 0.5) || (dir > 0 && fl.contentY <= minY + 0.5)) {
                    fl.cancelFlick()
                } else {
                    fl.flick(0, dir * nextSpeed)
                }
                event.accepted = true
                return
            }

            event.accepted = false
        }
    }

    function loadLocalEditorFromSelection() {
        var sel = backend.selectedLocal
        localEditingNew = false
        localIdExplicit = false
        localBodyPreviewMode = false
        draftReturnMode = -1
        if (!sel || !sel.id) {
            editOriginalId = ""
            editOriginalActive = true
            editOriginalDbIdentity = backend.captureLocalDbIdentityForDraft() || ""
            editOriginalUpdatedAt = ""
            editOriginalDigest = ""
            editPackId = backend.activePackId
            editUpstreamDb = backend.activeUpstreamDb
            editLocalDb = backend.activeLocalDb
            editId = ""
            editKind = "override"
            editTitle = ""
            editSummary = ""
            editBody = ""
            editTags = ""
            editSupersedes = ""
            editSourceSlug = ""
            editSourceType = ""
            editOriginalSourceSlug = ""
            editOriginalSourceType = ""
            editRelation = ""
            editDirty = false
            return
        }
        editOriginalId = sel.id || ""
        editOriginalActive = (sel.active !== false)
        editOriginalDbIdentity = backend.captureLocalDbIdentityForDraft() || ""
        editOriginalUpdatedAt = sel.updatedAt || ""
        editOriginalDigest = sel.revisionDigest || ""
        editPackId = backend.activePackId
        editUpstreamDb = backend.activeUpstreamDb
        editLocalDb = backend.activeLocalDb
        editId = sel.id || ""
        editKind = sel.kind || "logbook"
        editTitle = sel.title || ""
        editSummary = sel.summary || ""
        editBody = sel.body || ""
        editTags = sel.tags || ""
        editSupersedes = sel.supersedes || ""
        editSourceSlug = sel.sourceSlug || ""
        editSourceType = ""
        editOriginalSourceSlug = editSourceSlug.trim()
        editOriginalSourceType = ""
        editRelation = sel.relation || ""
        editDirty = false
    }

    function guardDirty(actionFn, cancelFn) {
        if (!win.editDirty) {
            actionFn(false)
            return
        }
        win.pendingDiscardAction = actionFn
        win.pendingDiscardCancel = cancelFn || null
        confirmDiscardDialog.open()
    }

    function startNewLocalEntry(draft, returnMode) {
        if (backend.activePackId === "")
            return
        guardDirty(function() {
            draftReturnMode = (returnMode !== undefined && returnMode >= 0) ? returnMode : -1
            localEditingNew = true
            localIdExplicit = false
            localBodyPreviewMode = false
            editOriginalId = ""
            editOriginalActive = true
            editOriginalDbIdentity = backend.captureLocalDbIdentityForDraft() || ""
            editOriginalUpdatedAt = ""
            editOriginalDigest = ""
            editPackId = backend.activePackId
            editUpstreamDb = backend.activeUpstreamDb
            editLocalDb = backend.activeLocalDb
            editId = draft ? (draft.id || "") : ""
            editKind = draft ? (draft.kind || "logbook") : "logbook"
            editTitle = draft ? (draft.title || "") : ""
            editSummary = draft ? (draft.summary || "") : ""
            editBody = draft ? (draft.body || "") : ""
            editTags = draft ? (draft.tags || "") : ""
            editSupersedes = draft ? (draft.supersedes || "") : ""
            editSourceSlug = draft ? (draft.sourceSlug || "") : ""
            editSourceType = draft ? (draft.sourceType || "") : ""
            editOriginalSourceSlug = editSourceSlug.trim()
            editOriginalSourceType = editSourceType
            editRelation = draft ? (draft.relation || "") : ""
            editDirty = !!draft
            win.mode = 1
            win.compactDetailOpen = true
            localTitleField.forceActiveFocus()
        })
    }

    function startFromUpstream(draftMode) {
        if (!backend.upstreamHealthy)
            return
        var draft = backend.draftFromUpstream(backend.selectedUpstreamId, draftMode)
        if (draft && draft.title)
            startNewLocalEntry(draft, 0)
    }

    function cancelLocalEdit() {
        var backTo = draftReturnMode
        loadLocalEditorFromSelection()
        focusSink.forceActiveFocus()
        if (backTo >= 0) {
            win.mode = backTo
            win.compactDetailOpen = win.compactWidth
        } else if (win.compactWidth && editOriginalId === "") {
            win.compactDetailOpen = false
        }
    }

    function saveCurrentLocal() {
        if (!win.localEditorActive)
            return false
        if (editTitle.trim() === "" || editBody.trim() === "")
            return false
        var wasNew = win.localEditingNew
        var targetId = wasNew ? win.editId : win.editOriginalId
        var autoId = wasNew && (win.editId.trim() === "" || !win.localIdExplicit)
        win.savingLocal = true
        try {
            var savedId = backend.saveLocalEntryForPack(
                win.editPackId, win.editUpstreamDb, win.editLocalDb,
                targetId, editKind, editTitle, editSummary, editBody,
                editTags, editSupersedes, editSourceSlug, editRelation,
                wasNew, autoId, win.editSourceType,
                win.editOriginalDbIdentity,
                wasNew ? "" : win.editOriginalUpdatedAt,
                wasNew ? "" : win.editOriginalDigest,
                !wasNew
            )
            if (savedId !== "") {
                var rev = backend.lastSavedLocalRevision()
                if (!rev || rev.id !== savedId)
                    return false
                localEditingNew = false
                localIdExplicit = false
                draftReturnMode = -1
                editOriginalId = savedId
                editOriginalActive = (rev.active !== false)
                editOriginalDbIdentity = rev.dbIdentity || ""
                editOriginalUpdatedAt = rev.updatedAt || ""
                editOriginalDigest = rev.revisionDigest || ""
                editPackId = backend.activePackId
                editUpstreamDb = backend.activeUpstreamDb
                editLocalDb = backend.activeLocalDb
                editId = savedId
                editKind = rev.kind || editKind
                editTitle = rev.title !== undefined ? String(rev.title) : editTitle
                editSummary = rev.summary !== undefined ? String(rev.summary) : ""
                editBody = rev.body !== undefined ? String(rev.body) : editBody
                editTags = rev.tags !== undefined ? String(rev.tags) : ""
                editSupersedes = rev.supersedes !== undefined ? String(rev.supersedes) : ""
                editSourceSlug = rev.sourceSlug !== undefined ? String(rev.sourceSlug) : ""
                editRelation = rev.relation !== undefined ? String(rev.relation) : ""
                editOriginalSourceSlug = editSourceSlug.trim()
                editOriginalSourceType = ""
                editSourceType = ""
                editDirty = false
                win.savingLocal = false
                if (win.editPackId !== backend.activePackId
                        || win.editUpstreamDb !== backend.activeUpstreamDb
                        || win.editLocalDb !== backend.activeLocalDb
                        || win.editOriginalDbIdentity !== backend.activeLocalDbIdentity) {
                    win.loadLocalEditorFromSelection()
                }
                return true
            }
            var createdIdent = backend.lastCreatedLocalDbIdentity()
            if (wasNew && win.editOriginalDbIdentity === "__ABSENT__" && createdIdent !== "")
                win.editOriginalDbIdentity = createdIdent
            return false
        } finally {
            win.savingLocal = false
        }
    }

    function healthColor(health) {
        if (health === "healthy")
            return win.okColor
        if (health === "update-available" || health === "rebuild-needed")
            return theme.accent
        return win.dangerColor
    }

    function auditDotColor(itemData) {
        if (!itemData)
            return win.mutedColor
        if (itemData.hasDanger)
            return win.dangerColor
        if (itemData.auditStatus === "corrected")
            return win.infoColor
        if (itemData.auditStatus === "unaudited" || itemData.auditStatus === "gapfill-unaudited")
            return win.warnColor
        return win.okColor
    }

    function tierLabel(tier) {
        if (tier === "user-actionable")
            return qsTr("User")
        if (tier === "os-stock")
            return qsTr("OS Stock")
        if (tier === "vendor-builtin")
            return qsTr("Vendor")
        if (tier === "plugin-managed")
            return qsTr("Plugin")
        if (tier === "managed-opinionated")
            return qsTr("Managed")
        if (tier === "broken-symlink")
            return qsTr("Broken")
        return tier || ""
    }

    function tierColor(tier) {
        if (tier === "user-actionable")
            return theme.accent
        if (tier === "os-stock")
            return win.infoColor
        if (tier === "vendor-builtin")
            return win.mutedColor
        if (tier === "plugin-managed")
            return theme.colors.magenta || win.infoColor
        if (tier === "managed-opinionated")
            return win.okColor
        if (tier === "broken-symlink")
            return win.dangerColor
        return theme.foreground
    }

    function filteredAuditSkills() {
        var out = []
        var rep = backend.auditReport || ({})
        var q = win.auditSearch.trim().toLowerCase()
        var tf = win.auditTierFilter

        if (tf !== "broken-symlink") {
            var skills = rep.skills || []
            for (var i = 0; i < skills.length; ++i) {
                var sk = skills[i]
                if (tf !== "all" && sk.tier !== tf)
                    continue
                if (q !== "") {
                    var hay = (sk.name + " " + (sk.frontmatter_name || "") + " " + (sk.primary_tool || "") + " " + (sk.description || "") + " " + (sk.resolved_dir || "")).toLowerCase()
                    if (hay.indexOf(q) < 0)
                        continue
                }
                out.push(sk)
            }
        }
        if (tf === "all" || tf === "broken-symlink") {
            var broken = rep.broken_symlinks || []
            for (var j = 0; j < broken.length; ++j) {
                var br = broken[j]
                if (q !== "") {
                    var bhay = ((br.name || "") + " " + (br.tool || "") + " " + (br.entry_path || "") + " " + (br.error || "")).toLowerCase()
                    if (bhay.indexOf(q) < 0)
                        continue
                }
                out.push({
                    "name": br.name || "broken",
                    "frontmatter_name": br.name || "broken",
                    "description": backend.formatDisplayText(br.error || qsTr("Broken or unreadable skill symlink")),
                    "tier": "broken-symlink",
                    "primary_tool": br.tool || "",
                    "resolved_dir": br.entry_path || "",
                    "frontmatter_tokens": 0,
                    "total_tokens": 0,
                    "frontmatter_bytes": 0,
                    "total_bytes": 0,
                    "locations": [{
                        "tool": br.tool || "",
                        "entry_path": br.entry_path || "",
                        "is_symlink": !!br.is_symlink,
                        "symlink_target": br.symlink_target || "",
                        "tier": "broken-symlink"
                    }],
                    "warnings": br.warnings || []
                })
            }
        }
        return out
    }

    function driftEntries() {
        var diff = backend.observedDiff || ({})
        var out = []
        var mod = diff.modified || []
        for (var i = 0; i < mod.length; ++i)
            out.push(Object.assign({}, mod[i], { "changeKind": "modified" }))
        var rem = diff.removed || []
        for (var j = 0; j < rem.length; ++j)
            out.push(Object.assign({}, rem[j], { "changeKind": "removed" }))
        var add = diff.added || []
        for (var k = 0; k < add.length; ++k)
            out.push(Object.assign({}, add[k], { "changeKind": "added" }))
        var sdr = diff.source_drifts || []
        for (var s = 0; s < sdr.length; ++s) {
            var sd = sdr[s]
            out.push(Object.assign({}, sd, {
                "changeKind": sd.status === "removed" ? "source-removed" : "source-modified"
            }))
        }
        var reap = diff.reappeared_slots || []
        for (var r = 0; r < reap.length; ++r)
            out.push(Object.assign({}, reap[r], { "changeKind": "reappeared" }))
        out.sort(function(a, b) {
            var ar = a.override_review_needed ? 0 : (a.changeKind === "reappeared" ? 1 : 2)
            var br = b.override_review_needed ? 0 : (b.changeKind === "reappeared" ? 1 : 2)
            if (ar !== br)
                return ar - br
            return String(a.slug || "").localeCompare(String(b.slug || ""))
        })
        return out
    }

    function openImportDialogForSkill(sk) {
        if (!sk || !sk.locations || sk.locations.length === 0)
            return
        win.importSkillPath = sk.locations[0].entry_path || sk.resolved_dir || ""
        win.importSkillTier = sk.tier || ""
        win.importSkillName = sk.name || ""
        win.importIncludeOsStock = (sk.tier === "os-stock")
        win.importAllowScoutFindings = false
        importSlugField.text = ""
        backend.clearImportPreview()
        importSkillDialog.open()
    }

    function openImportDialogForDriftItem(item) {
        if (!item)
            return
        var sp = item.resolved_dir || item.source_path || ""
        var stier = item.source_tier || item.tier || "user-actionable"
        if (!sp) {
            var skills = (backend.auditReport && backend.auditReport.skills) || []
            for (var i = 0; i < skills.length; ++i) {
                var sk = skills[i]
                if ((sk.name || "") === (item.name || "") && (sk.tier || "") === (item.tier || "")) {
                    if (sk.locations && sk.locations.length > 0)
                        sp = sk.locations[0].entry_path || sk.resolved_dir || ""
                    else
                        sp = sk.resolved_dir || ""
                    break
                }
            }
        }
        if (!sp)
            return
        win.importSkillPath = sp
        win.importSkillTier = stier
        win.importSkillName = item.name || item.slug || ""
        win.importIncludeOsStock = (stier === "os-stock")
        win.importAllowScoutFindings = false
        importSlugField.text = item.slug || ""
        if (item.pack_id) {
            var ulist = backend.userEditablePacks || []
            for (var j = 0; j < ulist.length; ++j) {
                if (ulist[j].id === item.pack_id) {
                    importTargetPackCombo.currentIndex = j
                    break
                }
            }
        }
        backend.clearImportPreview()
        importSkillDialog.open()
    }

    function askAuditConfirm(actionKey, titleText, bodyText) {
        win.pendingAuditConfirmAction = actionKey
        win.pendingAuditConfirmTitle = titleText
        win.pendingAuditConfirmBody = bodyText
        auditConfirmDialog.open()
    }

    function driftKindLabel(kind) {
        if (kind === "modified")
            return qsTr("modified")
        if (kind === "removed")
            return qsTr("removed")
        if (kind === "added")
            return qsTr("added")
        if (kind === "source-modified")
            return qsTr("source modified")
        if (kind === "source-removed")
            return qsTr("source removed")
        if (kind === "reappeared")
            return qsTr("reappeared")
        return kind || ""
    }

    function isPurgeStaged(pathStr) {
        return (win.stagedPurgePaths || []).indexOf(String(pathStr || "")) >= 0
    }

    function togglePurgeStage(pathStr) {
        var p = String(pathStr || "")
        if (!p)
            return
        var next = (win.stagedPurgePaths || []).slice()
        var idx = next.indexOf(p)
        if (idx >= 0)
            next.splice(idx, 1)
        else
            next.push(p)
        win.stagedPurgePaths = next
        backend.clearMemoryPurgePlan()
    }

    function filteredMemories() {
        var all = (backend.memoryReport && backend.memoryReport.entries) || []
        var q = String(win.memorySearch || "").trim().toLowerCase()
        var out = []
        for (var i = 0; i < all.length; ++i) {
            var e = all[i]
            if (win.memoryAgentFilter !== "all" && (e.agent || "") !== win.memoryAgentFilter)
                continue
            if (win.memoryFilter === "orphans" && (e.scope || "") !== "orphaned")
                continue
            if (win.memoryFilter === "lint" && (e.lint_max_severity || "none") === "none")
                continue
            if (q !== "") {
                var hay = ((e.title || "") + " " + (e.agent || "") + " " + (e.project_path || "") + " " + (e.body || "")).toLowerCase()
                if (hay.indexOf(q) < 0)
                    continue
            }
            out.push(e)
        }
        if (win.memoryFilter === "project") {
            out.sort(function(a, b) {
                var ap = a.project_path || "~global"
                var bp = b.project_path || "~global"
                if (ap !== bp)
                    return ap.localeCompare(bp)
                return String(a.agent || "").localeCompare(String(b.agent || ""))
            })
        }
        return out
    }

    function openPromoteMemoryDialog(entry) {
        if (!entry)
            return
        win.promoteMemoryEntryId = entry.id || ""
        win.promoteMemoryTitle = entry.title || ""
        win.promoteMemoryHasHighLint = (entry.lint_max_severity === "high")
        win.promoteAllowSensitive = false
        win.promoteKind = "logbook"
        promoteMemoryDialog.open()
    }

    function lintBadgeColor(sev) {
        if (sev === "high")
            return win.dangerColor
        if (sev === "medium")
            return win.warnColor
        return win.mutedColor
    }

    function runConfirmedAuditAction() {
        const act = win.pendingAuditConfirmAction
        win.pendingAuditConfirmAction = ""
        if (act === "sync-observed")
            backend.runSyncObserved()
        else if (act === "apply-cleanup")
            backend.runApplyCleanup(win.pendingCleanupPackId, win.pendingCleanupIncludeOsStock, win.pendingCleanupMode)
        else if (act === "restore-cleanup" && backend.lastCleanupManifest !== "")
            backend.runRestoreCleanup(backend.lastCleanupManifest, false)
        else if (act === "apply-memory-purge") {
            backend.runApplyMemoryPurge(win.stagedPurgePaths)
            win.stagedPurgePaths = []
        } else if (act === "restore-memory-purge" && backend.lastMemoryPurgeManifest !== "")
            backend.runRestoreMemoryPurge(backend.lastMemoryPurgeManifest, false)
    }

    function openCleanupDialogConfirm(applyMode) {
        if (applyMode && win.cleanupPlanMatches) {
            win.pendingCleanupPackId = win.auditCleanupPackId
            win.pendingCleanupIncludeOsStock = win.auditCleanupIncludeOsStock
            win.pendingCleanupMode = win.auditCleanupMode
            if (win.auditCleanupMode === "stub") {
                win.askAuditConfirm(
                    "apply-cleanup",
                    qsTr("Replace skills with thin stubs?"),
                    qsTr("Matching imported skills will be backed up with a restore manifest and replaced by minimal real-directory SKILL.md stubs.")
                )
            } else {
                win.askAuditConfirm(
                    "apply-cleanup",
                    qsTr("Apply reversible cleanup?"),
                    qsTr("Matching imported standalone skills will be moved into the displaced backup directory with a restore manifest.")
                )
            }
        }
    }

    Connections {
        target: backend
        function onSelectedLocalChanged() {
            if (!win.localEditingNew && !win.editDirty && !win.savingLocal)
                win.loadLocalEditorFromSelection()
        }
        function onActivePackChanged() {
            if (!win.editDirty && !win.savingLocal) {
                win.localEditingNew = false
                win.localIdExplicit = false
                win.loadLocalEditorFromSelection()
            }
        }
    }

    Component.onCompleted: {
        loadLocalEditorFromSelection()
        if (win.mode === 3 && backend.auditReport.summary === undefined && !backend.auditBusy && !backend.busy)
            backend.runSkillAudit()
        else if (win.mode === 4 && backend.memoryReport.summary === undefined && !backend.auditBusy && !backend.busy)
            backend.runMemoryAudit()
    }

    // Keyboard shortcuts
    Shortcut { sequence: "1"; enabled: !win.typing; onActivated: win.guardDirty(function() { win.mode = 0; win.compactDetailOpen = false }) }
    Shortcut { sequence: "2"; enabled: !win.typing; onActivated: win.guardDirty(function() { win.mode = 1; win.compactDetailOpen = false }) }
    Shortcut { sequence: "3"; enabled: !win.typing; onActivated: win.guardDirty(function() { win.mode = 2; win.compactDetailOpen = false }) }
    Shortcut { sequence: "4"; enabled: !win.typing; onActivated: win.guardDirty(function() { win.mode = 3; win.compactDetailOpen = false }) }
    Shortcut { sequence: "5"; enabled: !win.typing; onActivated: win.guardDirty(function() { win.mode = 4; win.compactDetailOpen = false }) }
    Shortcut {
        sequence: "/"
        enabled: !win.typing && (win.mode < 2 || (win.mode === 3 && win.auditSubTab === 0))
        onActivated: {
            if (win.mode === 0)
                upstreamSearchField.forceActiveFocus()
            else if (win.mode === 1)
                localSearchField.forceActiveFocus()
            else if (win.mode === 3 && win.auditSubTab === 0)
                auditSearchField.forceActiveFocus()
        }
    }
    Shortcut {
        sequence: "Ctrl+K"
        enabled: win.mode < 2 || (win.mode === 3 && win.auditSubTab === 0)
        onActivated: {
            if (win.mode === 0)
                upstreamSearchField.forceActiveFocus()
            else if (win.mode === 1)
                localSearchField.forceActiveFocus()
            else if (win.mode === 3 && win.auditSubTab === 0)
                auditSearchField.forceActiveFocus()
        }
    }
    Shortcut { sequence: "Ctrl+N"; enabled: backend.activePackId !== ""; onActivated: win.startNewLocalEntry(null, -1) }
    Shortcut { sequence: "Ctrl+S"; enabled: win.mode === 1; onActivated: win.saveCurrentLocal() }
    Shortcut {
        sequence: "Escape"
        enabled: !helpPopup.opened && !addPackDialog.opened && !newPackDialog.opened && !importSkillDialog.opened
            && !auditConfirmDialog.opened && !deleteConfirmDialog.opened && !maintConfirmDialog.opened && !confirmDiscardDialog.opened
            && ((win.mode === 1 && (win.localEditingNew || win.editDirty)) || win.compactDetailOpen)
        onActivated: {
            if (win.mode === 1 && (win.localEditingNew || win.editDirty))
                win.cancelLocalEdit()
            else if (win.compactDetailOpen)
                win.compactDetailOpen = false
        }
    }
    Shortcut {
        sequence: "Up"
        enabled: !win.typing && win.mode < 2
        onActivated: {
            if (win.mode === 0 && upstreamList.count > 0) {
                upstreamList.decrementCurrentIndex()
                if (upstreamList.currentIndex >= 0)
                    backend.selectUpstream(backend.upstreamItems[upstreamList.currentIndex].id)
            } else if (win.mode === 1 && localList.count > 0) {
                var targetIdx = Math.max(0, localList.currentIndex - 1)
                var targetId = backend.localItems[targetIdx].id
                win.guardDirty(function() {
                    localList.currentIndex = targetIdx
                    win.localEditingNew = false
                    backend.selectLocal(targetId)
                    win.loadLocalEditorFromSelection()
                })
            }
        }
    }
    Shortcut {
        sequence: "Down"
        enabled: !win.typing && win.mode < 2
        onActivated: {
            if (win.mode === 0 && upstreamList.count > 0) {
                upstreamList.incrementCurrentIndex()
                if (upstreamList.currentIndex >= 0)
                    backend.selectUpstream(backend.upstreamItems[upstreamList.currentIndex].id)
            } else if (win.mode === 1 && localList.count > 0) {
                var targetIdx = Math.min(localList.count - 1, localList.currentIndex + 1)
                var targetId = backend.localItems[targetIdx].id
                win.guardDirty(function() {
                    localList.currentIndex = targetIdx
                    win.localEditingNew = false
                    backend.selectLocal(targetId)
                    win.loadLocalEditorFromSelection()
                })
            }
        }
    }
    Shortcut { sequence: "?"; enabled: !win.typing; onActivated: helpPopup.open() }
    Shortcut { sequence: "F1"; onActivated: helpPopup.open() }
    Shortcut { sequence: "Q"; enabled: !win.typing; onActivated: win.guardDirty(function() { Qt.quit() }) }
    Shortcut { sequence: "Ctrl+Q"; onActivated: win.guardDirty(function() { Qt.quit() }) }

    Item {
        id: focusSink
        focus: true
        anchors.fill: parent
        LayoutMirroring.enabled: win.rightToLeft
        LayoutMirroring.childrenInherit: true

        ColumnLayout {
            anchors.fill: parent
            spacing: 0

            // Top toolbar
            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: headerCol.implicitHeight + 12
                color: win.surfaceColor

                ColumnLayout {
                    id: headerCol
                    anchors.fill: parent
                    anchors.leftMargin: 12
                    anchors.rightMargin: 12
                    anchors.topMargin: 6
                    anchors.bottomMargin: 6
                    spacing: 4

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 10

                        ColumnLayout {
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            spacing: 1

                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 6

                                Label {
                                    text: qsTr("Opinionated AI")
                                    textFormat: Text.PlainText
                                    font.pixelSize: win.px(14)
                                    font.weight: Font.DemiBold
                                    font.letterSpacing: 0.3
                                    color: theme.foreground
                                }

                                Rectangle {
                                    Layout.preferredWidth: 8
                                    Layout.preferredHeight: 8
                                    radius: 4
                                    color: win.healthColor(backend.packStatus.health || "healthy")
                                }

                                UiCombo {
                                    id: packSelector
                                    objectName: "packSelector"
                                    visible: backend.packs.length > 1
                                    Layout.preferredWidth: 160
                                    model: backend.packs
                                    textRole: "name"
                                    function activePackIndex() {
                                        for (let i = 0; i < backend.packs.length; ++i) {
                                            if (backend.packs[i].id === backend.activePackId)
                                                return i
                                        }
                                        return 0
                                    }
                                    currentIndex: activePackIndex()
                                    onActivated: function(idx) {
                                        if (idx >= 0 && idx < backend.packs.length) {
                                            var targetId = backend.packs[idx].id
                                            if (targetId === backend.activePackId) {
                                                packSelector.currentIndex = Qt.binding(packSelector.activePackIndex)
                                                return
                                            }
                                            win.guardDirty(
                                                function() {
                                                    backend.selectPack(targetId)
                                                    packSelector.currentIndex = Qt.binding(packSelector.activePackIndex)
                                                },
                                                function() {
                                                    packSelector.currentIndex = Qt.binding(packSelector.activePackIndex)
                                                }
                                            )
                                        } else {
                                            packSelector.currentIndex = Qt.binding(packSelector.activePackIndex)
                                        }
                                    }
                                }

                                Rectangle {
                                    visible: !win.compactWidth && backend.packs.length <= 1 && backend.activePackName !== ""
                                    radius: Math.min(4, theme.radius)
                                    color: "transparent"
                                    border.color: win.subtleBorder
                                    border.width: 1
                                    implicitWidth: singlePackLabel.implicitWidth + 14
                                    implicitHeight: Math.max(22, win.px(19))

                                    Label {
                                        id: singlePackLabel
                                        anchors.centerIn: parent
                                        text: backend.activePackName
                                        textFormat: Text.PlainText
                                        font.pixelSize: win.px(10)
                                        color: win.mutedColor
                                    }
                                }
                            }

                            Label {
                                Layout.fillWidth: true
                                textFormat: Text.PlainText
                                elide: Text.ElideRight
                                font.pixelSize: win.px(11)
                                color: win.mutedColor
                                text: {
                                    var st = backend.packStatus
                                    if (!st || !st.upstreamExists)
                                        return qsTr("No active upstream database loaded")
                                    return qsTr("%1 upstream · %2 local · %3")
                                        .arg(st.corpusCount || 0)
                                        .arg(st.localActiveTotal || 0)
                                        .arg(st.health || "healthy")
                                }
                            }
                        }

                        // Segmented 5-mode switcher
                        RowLayout {
                            spacing: 6

                            Repeater {
                                model: [
                                    { idx: 0, obj: "tabUpstream", label: qsTr("Upstream (RO)") },
                                    { idx: 1, obj: "tabLocal", label: qsTr("Local (RW)") },
                                    { idx: 2, obj: "tabMaintenance", label: qsTr("Maintenance") },
                                    { idx: 3, obj: "tabAudit", label: qsTr("Skills Audit") },
                                    { idx: 4, obj: "tabMemory", label: qsTr("Memory") }
                                ]

                                delegate: UiBtn {
                                    required property var modelData
                                    objectName: modelData.obj
                                    text: modelData.idx === 3 && ((backend.observedDiff.override_review_needed_count || 0) > 0)
                                        ? qsTr("%1 (!%2)").arg(modelData.label).arg(backend.observedDiff.override_review_needed_count)
                                        : modelData.label
                                    compact: win.compactWidth
                                    accentFill: win.mode === modelData.idx
                                    subtle: win.mode !== modelData.idx
                                    onClicked: {
                                        focusSink.forceActiveFocus()
                                        var nextIdx = modelData.idx
                                        if (win.mode === nextIdx) {
                                            win.compactDetailOpen = false
                                            return
                                        }
                                        win.guardDirty(function() {
                                            win.mode = nextIdx
                                            win.compactDetailOpen = false
                                        })
                                    }
                                }
                            }

                            UiBtn {
                                objectName: "helpButton"
                                text: "?"
                                subtle: true
                                Layout.preferredWidth: 34
                                leftPadding: 0
                                rightPadding: 0
                                onClicked: helpPopup.open()
                            }
                        }
                    }
                }
            }

            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 1
                color: win.borderColor
                opacity: 0.6
            }

            // Main content stack
            StackLayout {
                Layout.fillWidth: true
                Layout.fillHeight: true
                currentIndex: win.mode

                // ==================== MODE 0: UPSTREAM (READ-ONLY) ====================
                Item {
                    RowLayout {
                        anchors.fill: parent
                        spacing: 0

                        // Left upstream list pane
                        Rectangle {
                            visible: !win.compactWidth || !win.compactDetailOpen
                            Layout.preferredWidth: win.compactWidth ? win.width : 350
                            Layout.fillWidth: win.compactWidth
                            Layout.fillHeight: true
                            color: win.surfaceColor

                            ColumnLayout {
                                anchors.fill: parent
                                anchors.margins: 8
                                spacing: 6

                                UiField {
                                    id: upstreamSearchField
                                    objectName: "upstreamSearch"
                                    Layout.fillWidth: true
                                    placeholderText: backend.upstreamSection === "skills"
                                        ? qsTr("Search skills (name, description, body)...")
                                        : (backend.upstreamSection === "assets"
                                            ? qsTr("Filter assets...")
                                            : qsTr("Search upstream (FTS5)..."))
                                    text: backend.upstreamSearch
                                    onTextChanged: backend.upstreamSearch = text
                                }

                                // Source section buttons (Skills / Assets / Corpora)
                                RowLayout {
                                    Layout.fillWidth: true
                                    spacing: 4

                                    UiBtn {
                                        objectName: "upstreamSectionSkillsBtn"
                                        Layout.fillWidth: true
                                        compact: true
                                        visible: backend.hasSkills
                                        text: qsTr("Skills")
                                        accentFill: backend.upstreamSection === "skills"
                                        subtle: backend.upstreamSection !== "skills"
                                        onClicked: backend.upstreamSection = "skills"
                                    }
                                    UiBtn {
                                        objectName: "upstreamSectionAssetsBtn"
                                        Layout.fillWidth: true
                                        compact: true
                                        visible: backend.hasAssets
                                        text: qsTr("Assets")
                                        accentFill: backend.upstreamSection === "assets"
                                        subtle: backend.upstreamSection !== "assets"
                                        onClicked: backend.upstreamSection = "assets"
                                    }
                                    UiBtn {
                                        objectName: "upstreamSectionCorporaBtn"
                                        Layout.fillWidth: true
                                        compact: true
                                        visible: backend.hasProblems
                                        text: qsTr("Corpora")
                                        accentFill: backend.upstreamSection === "corpus"
                                        subtle: backend.upstreamSection !== "corpus"
                                        onClicked: backend.upstreamSection = "corpus"
                                    }
                                }

                                // Corpus category + provenance filters
                                RowLayout {
                                    Layout.fillWidth: true
                                    visible: backend.upstreamSection === "corpus" && backend.hasProblems
                                    spacing: 6

                                    UiCombo {
                                        Layout.fillWidth: true
                                        model: backend.upstreamCategories
                                        textRole: "label"
                                        currentIndex: {
                                            for (let i = 0; i < backend.upstreamCategories.length; ++i) {
                                                if (backend.upstreamCategories[i].key === backend.upstreamCategory)
                                                    return i
                                            }
                                            return 0
                                        }
                                        onActivated: function(idx) {
                                            if (idx >= 0 && idx < backend.upstreamCategories.length)
                                                backend.upstreamCategory = backend.upstreamCategories[idx].key
                                        }
                                    }

                                    UiCombo {
                                        Layout.preferredWidth: 140
                                        model: [
                                            { key: "", label: qsTr("All status") },
                                            { key: "ok", label: qsTr("Audited ok") },
                                            { key: "corrected", label: qsTr("Corrected") },
                                            { key: "danger", label: qsTr("Danger") },
                                            { key: "unaudited", label: qsTr("Unaudited") }
                                        ]
                                        textRole: "label"
                                        onActivated: function(idx) {
                                            backend.upstreamStatusFilter = model[idx].key
                                        }
                                    }
                                }

                                // Skills vendor/source + doc scope filters
                                RowLayout {
                                    Layout.fillWidth: true
                                    visible: backend.upstreamSection === "skills" && backend.hasSkills
                                    spacing: 6

                                    UiCombo {
                                        objectName: "upstreamSkillSourceCombo"
                                        Layout.fillWidth: true
                                        visible: backend.upstreamSkillSources.length > 1
                                        model: backend.upstreamSkillSources
                                        textRole: "label"
                                        currentIndex: {
                                            for (let i = 0; i < backend.upstreamSkillSources.length; ++i) {
                                                if (backend.upstreamSkillSources[i].key === backend.upstreamSkillSource)
                                                    return i
                                            }
                                            return 0
                                        }
                                        onActivated: function(idx) {
                                            if (idx >= 0 && idx < backend.upstreamSkillSources.length)
                                                backend.upstreamSkillSource = backend.upstreamSkillSources[idx].key
                                        }
                                    }

                                    UiCombo {
                                        objectName: "upstreamSkillDocFilterCombo"
                                        Layout.preferredWidth: backend.upstreamSkillSources.length > 1 ? 132 : -1
                                        Layout.fillWidth: backend.upstreamSkillSources.length <= 1
                                        model: [
                                            { key: "", label: qsTr("All docs") },
                                            { key: "skill_md", label: qsTr("SKILL.md only") },
                                            { key: "linked", label: qsTr("Linked local") }
                                        ]
                                        textRole: "label"
                                        currentIndex: {
                                            for (let i = 0; i < model.length; ++i) {
                                                if (model[i].key === backend.upstreamSkillDocFilter)
                                                    return i
                                            }
                                            return 0
                                        }
                                        onActivated: function(idx) {
                                            backend.upstreamSkillDocFilter = model[idx].key
                                        }
                                    }
                                }

                                UiCombo {
                                    objectName: "upstreamSkillTierCombo"
                                    Layout.fillWidth: true
                                    visible: backend.upstreamSection === "skills" && backend.hasSkills && backend.upstreamSkillTiers.length > 1
                                    model: backend.upstreamSkillTiers
                                    textRole: "label"
                                    currentIndex: {
                                        for (let i = 0; i < backend.upstreamSkillTiers.length; ++i) {
                                            if (backend.upstreamSkillTiers[i].key === backend.upstreamSkillTier)
                                                return i
                                        }
                                        return 0
                                    }
                                    onActivated: function(idx) {
                                        if (idx >= 0 && idx < backend.upstreamSkillTiers.length)
                                            backend.upstreamSkillTier = backend.upstreamSkillTiers[idx].key
                                    }
                                }

                                Label {
                                    Layout.fillWidth: true
                                    textFormat: Text.PlainText
                                    font.pixelSize: win.px(10)
                                    color: win.mutedColor
                                    text: qsTr("Showing %1 of %2").arg(backend.upstreamItems.length).arg(backend.upstreamTotalCount)
                                }

                                Item {
                                    Layout.fillWidth: true
                                    Layout.fillHeight: true

                                    ListView {
                                        id: upstreamList
                                        objectName: "upstreamList"
                                        anchors.fill: parent
                                        clip: true
                                        spacing: 2
                                        model: backend.upstreamItems
                                        ScrollBar.vertical: ScrollBar {}
                                        UiWheelScroll { targetFlickable: upstreamList }
                                        delegate: Rectangle {
                                            id: upRow
                                            required property int index
                                            required property var modelData
                                            width: ListView.view.width
                                            height: Math.max(46, Math.round(42 * theme.textScale))
                                            radius: Math.min(4, theme.radius)
                                            color: modelData.id === backend.selectedUpstreamId
                                                ? win.selectedRowBg
                                                : (upRowMouse.containsMouse ? win.hoverRowBg : "transparent")
                                            border.width: modelData.id === backend.selectedUpstreamId ? 1 : 0
                                            border.color: Qt.rgba(theme.accent.r, theme.accent.g, theme.accent.b, 0.45)

                                            RowLayout {
                                                anchors.fill: parent
                                                anchors.leftMargin: 8
                                                anchors.rightMargin: 8
                                                spacing: 6

                                                Rectangle {
                                                    Layout.preferredWidth: 8
                                                    Layout.preferredHeight: 8
                                                    radius: 4
                                                    color: (modelData.kind === "skill" && modelData.tier)
                                                        ? win.tierColor(modelData.tier)
                                                        : win.auditDotColor(modelData)
                                                }

                                                ColumnLayout {
                                                    Layout.fillWidth: true
                                                    Layout.minimumWidth: 0
                                                    spacing: 1

                                                    Label {
                                                        Layout.fillWidth: true
                                                        text: modelData.title || ""
                                                        textFormat: Text.PlainText
                                                        elide: Text.ElideRight
                                                        font.pixelSize: win.px(11.5)
                                                        font.weight: modelData.id === backend.selectedUpstreamId ? Font.Medium : Font.Normal
                                                        color: theme.foreground
                                                    }
                                                    Label {
                                                        Layout.fillWidth: true
                                                        text: (modelData.subtitle || "")
                                                            + (modelData.severity ? " · " + modelData.severity : "")
                                                            + (modelData.hasLocalLink ? " · " + qsTr("linked") : "")
                                                        textFormat: Text.PlainText
                                                        elide: Text.ElideRight
                                                        font.pixelSize: win.px(10)
                                                        color: win.mutedColor
                                                    }
                                                }

                                                Rectangle {
                                                    visible: modelData.kind === "skill" && !!modelData.tier
                                                    Layout.alignment: Qt.AlignVCenter
                                                    implicitWidth: rowTierLbl.implicitWidth + 10
                                                    implicitHeight: rowTierLbl.implicitHeight + 4
                                                    radius: Math.min(4, theme.radius)
                                                    color: Qt.rgba(win.tierColor(modelData.tier).r,
                                                                   win.tierColor(modelData.tier).g,
                                                                   win.tierColor(modelData.tier).b, 0.16)
                                                    border.width: 1
                                                    border.color: Qt.rgba(win.tierColor(modelData.tier).r,
                                                                          win.tierColor(modelData.tier).g,
                                                                          win.tierColor(modelData.tier).b, 0.45)

                                                    Label {
                                                        id: rowTierLbl
                                                        anchors.centerIn: parent
                                                        text: win.tierLabel(modelData.tier)
                                                        textFormat: Text.PlainText
                                                        font.pixelSize: win.px(9.5)
                                                        font.weight: Font.Medium
                                                        color: win.tierColor(modelData.tier)
                                                    }
                                                }
                                            }

                                            MouseArea {
                                                id: upRowMouse
                                                anchors.fill: parent
                                                hoverEnabled: true
                                                cursorShape: Qt.PointingHandCursor
                                                onClicked: {
                                                    upstreamList.currentIndex = index
                                                    backend.selectUpstream(modelData.id)
                                                    if (win.compactWidth)
                                                        win.compactDetailOpen = true
                                                }
                                            }
                                        }
                                    }

                                    Label {
                                        anchors.centerIn: parent
                                        visible: upstreamList.count === 0
                                        text: qsTr("No matching upstream records")
                                        textFormat: Text.PlainText
                                        color: win.mutedColor
                                    }
                                }
                            }
                        }

                        Rectangle {
                            visible: !win.compactWidth
                            Layout.preferredWidth: 1
                            Layout.fillHeight: true
                            color: win.borderColor
                            opacity: 0.5
                        }

                        // Right upstream detail pane (read-only + create linked override/clone/note)
                        Item {
                            visible: !win.compactWidth || win.compactDetailOpen
                            Layout.fillWidth: true
                            Layout.fillHeight: true

                            ColumnLayout {
                                anchors.fill: parent
                                anchors.margins: 12
                                spacing: 8

                                RowLayout {
                                    Layout.fillWidth: true
                                    spacing: 6
                                    visible: !!backend.selectedUpstream.id

                                    UiBtn {
                                        visible: win.compactWidth
                                        subtle: true
                                        text: qsTr("Back")
                                        onClicked: win.compactDetailOpen = false
                                    }

                                    Label {
                                        Layout.fillWidth: true
                                        text: backend.selectedUpstream.slug || ""
                                        textFormat: Text.PlainText
                                        elide: Text.ElideRight
                                        font.pixelSize: 12
                                        color: win.mutedColor
                                    }

                                    Rectangle {
                                        objectName: "upstreamDetailTierBadge"
                                        visible: backend.selectedUpstream.kind === "skill" && !!backend.selectedUpstream.tier
                                        Layout.alignment: Qt.AlignVCenter
                                        implicitWidth: detailTierLbl.implicitWidth + 12
                                        implicitHeight: detailTierLbl.implicitHeight + 6
                                        radius: Math.min(4, theme.radius)
                                        color: Qt.rgba(win.tierColor(backend.selectedUpstream.tier).r,
                                                       win.tierColor(backend.selectedUpstream.tier).g,
                                                       win.tierColor(backend.selectedUpstream.tier).b, 0.16)
                                        border.width: 1
                                        border.color: Qt.rgba(win.tierColor(backend.selectedUpstream.tier).r,
                                                              win.tierColor(backend.selectedUpstream.tier).g,
                                                              win.tierColor(backend.selectedUpstream.tier).b, 0.45)

                                        Label {
                                            id: detailTierLbl
                                            anchors.centerIn: parent
                                            text: win.tierLabel(backend.selectedUpstream.tier)
                                            textFormat: Text.PlainText
                                            font.pixelSize: win.px(10)
                                            font.weight: Font.Medium
                                            color: win.tierColor(backend.selectedUpstream.tier)
                                        }
                                    }

                                    UiBtn {
                                        objectName: "upstreamRenderToggle"
                                        compact: true
                                        subtle: true
                                        text: win.upstreamRendered ? qsTr("Raw") : qsTr("Rendered")
                                        onClicked: win.upstreamRendered = !win.upstreamRendered
                                    }

                                    UiBtn {
                                        objectName: "createOverrideBtn"
                                        visible: backend.selectedUpstream.kind !== "asset"
                                        enabled: backend.upstreamHealthy
                                        accentFill: true
                                        text: qsTr("Override")
                                        onClicked: win.startFromUpstream("override")
                                    }
                                    UiBtn {
                                        objectName: "cloneLocalBtn"
                                        visible: backend.selectedUpstream.kind !== "asset"
                                        enabled: backend.upstreamHealthy
                                        text: qsTr("Clone")
                                        onClicked: win.startFromUpstream("clone")
                                    }
                                    UiBtn {
                                        objectName: "addNoteBtn"
                                        visible: backend.selectedUpstream.kind !== "asset"
                                        enabled: backend.upstreamHealthy
                                        text: qsTr("Add Note")
                                        onClicked: win.startFromUpstream("note")
                                    }
                                }

                                Flickable {
                                    id: upstreamDetailFlick
                                    Layout.fillWidth: true
                                    Layout.fillHeight: true
                                    contentWidth: width
                                    contentHeight: upDetailCol.implicitHeight + 8
                                    clip: true
                                    visible: !!backend.selectedUpstream.id
                                    ScrollBar.vertical: ScrollBar {}
                                    UiWheelScroll { targetFlickable: upstreamDetailFlick }

                                    ColumnLayout {
                                        id: upDetailCol
                                        width: parent.width
                                        spacing: 8

                                        Label {
                                            objectName: "upstreamDetailTitle"
                                            Layout.fillWidth: true
                                            text: backend.selectedUpstream.title || ""
                                            textFormat: Text.PlainText
                                            wrapMode: Text.Wrap
                                            font.pixelSize: win.px(16)
                                            font.weight: Font.DemiBold
                                            font.letterSpacing: 0.1
                                            color: theme.foreground
                                        }

                                        Flow {
                                            Layout.fillWidth: true
                                            spacing: 5
                                            visible: backend.selectedUpstream.kind === "corpus"

                                            Repeater {
                                                model: {
                                                    var d = backend.selectedUpstream
                                                    var pills = []
                                                    if (d.auditStatus) pills.push("audit: " + d.auditStatus)
                                                    if (d.severity) pills.push(d.severity)
                                                    if (d.category) pills.push(d.category)
                                                    if (d.checkedAgainst) pills.push("checked: " + d.checkedAgainst)
                                                    return pills
                                                }
                                                delegate: Rectangle {
                                                    required property string modelData
                                                    radius: Math.min(4, theme.radius)
                                                    color: win.surfaceColor
                                                    border.color: win.subtleBorder
                                                    implicitWidth: pillLbl.implicitWidth + 12
                                                    implicitHeight: Math.max(20, win.px(19))
                                                    Label {
                                                        id: pillLbl
                                                        anchors.centerIn: parent
                                                        text: modelData
                                                        textFormat: Text.PlainText
                                                        font.pixelSize: win.px(10)
                                                        color: win.mutedColor
                                                    }
                                                }
                                            }
                                        }

                                        Rectangle {
                                            Layout.fillWidth: true
                                            visible: !!(backend.selectedUpstream.danger && backend.selectedUpstream.danger !== "")
                                            radius: Math.min(6, theme.radius)
                                            color: Qt.rgba(win.dangerColor.r, win.dangerColor.g, win.dangerColor.b, 0.08)
                                            border.color: Qt.rgba(win.dangerColor.r, win.dangerColor.g, win.dangerColor.b, 0.65)
                                            border.width: 1
                                            implicitHeight: dangerCol.implicitHeight + 16

                                            ColumnLayout {
                                                id: dangerCol
                                                anchors.fill: parent
                                                anchors.margins: 8
                                                spacing: 4
                                                Label {
                                                    text: qsTr("DANGER")
                                                    textFormat: Text.PlainText
                                                    font.pixelSize: win.px(10)
                                                    font.weight: Font.Medium
                                                    font.letterSpacing: 1.0
                                                    color: win.dangerColor
                                                }
                                                Label {
                                                    Layout.fillWidth: true
                                                    visible: win.upstreamRendered
                                                    textFormat: Text.RichText
                                                    text: win.upstreamRendered
                                                        ? backend.renderMarkdown(backend.selectedUpstream.danger || "", win.markdownPalette)
                                                        : ""
                                                    onLinkActivated: function(link) { win.openSafeExternalLink(link) }
                                                    wrapMode: Text.Wrap
                                                    lineHeight: 1.32
                                                    color: theme.foreground
                                                }
                                                Label {
                                                    Layout.fillWidth: true
                                                    visible: !win.upstreamRendered
                                                    textFormat: Text.PlainText
                                                    text: !win.upstreamRendered ? (backend.selectedUpstream.danger || "") : ""
                                                    wrapMode: Text.Wrap
                                                    lineHeight: 1.32
                                                    color: theme.foreground
                                                }
                                            }
                                        }

                                        Rectangle {
                                            Layout.fillWidth: true
                                            visible: !!(backend.selectedUpstream.linkedLocal && backend.selectedUpstream.linkedLocal.length > 0)
                                            radius: Math.min(6, theme.radius)
                                            color: Qt.rgba(theme.accent.r, theme.accent.g, theme.accent.b, 0.07)
                                            border.color: Qt.rgba(theme.accent.r, theme.accent.g, theme.accent.b, 0.5)
                                            border.width: 1
                                            implicitHeight: linkedCol.implicitHeight + 16

                                            ColumnLayout {
                                                id: linkedCol
                                                anchors.fill: parent
                                                anchors.margins: 8
                                                spacing: 5
                                                Label {
                                                    text: qsTr("Linked Local Entries")
                                                    textFormat: Text.PlainText
                                                    font.pixelSize: win.px(10)
                                                    font.weight: Font.Medium
                                                    font.letterSpacing: 0.9
                                                    color: theme.accent
                                                }
                                                Flow {
                                                    Layout.fillWidth: true
                                                    spacing: 6
                                                    Repeater {
                                                        model: backend.selectedUpstream.linkedLocal || []
                                                        delegate: UiBtn {
                                                            required property var modelData
                                                            compact: true
                                                            text: "[" + (modelData.relation || modelData.kind) + "] " + modelData.title
                                                            onClicked: {
                                                                var targetLocalId = modelData.id
                                                                win.guardDirty(function() {
                                                                    win.localEditingNew = false
                                                                    win.draftReturnMode = -1
                                                                    backend.selectLocal(targetLocalId)
                                                                    win.loadLocalEditorFromSelection()
                                                                    win.mode = 1
                                                                    win.compactDetailOpen = true
                                                                })
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        }

                                        // Corpus sections
                                        ColumnLayout {
                                            Layout.fillWidth: true
                                            visible: backend.selectedUpstream.kind === "corpus"
                                            spacing: 6

                                            Label {
                                                text: qsTr("SYMPTOM")
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(10)
                                                font.weight: Font.Medium
                                                font.letterSpacing: 1.0
                                                color: win.mutedColor
                                            }
                                            Label {
                                                Layout.fillWidth: true
                                                visible: win.upstreamRendered
                                                textFormat: Text.RichText
                                                text: win.upstreamRendered
                                                    ? backend.renderMarkdown(backend.selectedUpstream.symptom || "", win.markdownPalette)
                                                    : ""
                                                onLinkActivated: function(link) { win.openSafeExternalLink(link) }
                                                wrapMode: Text.Wrap
                                                lineHeight: 1.32
                                                color: theme.foreground
                                            }
                                            Label {
                                                Layout.fillWidth: true
                                                visible: !win.upstreamRendered
                                                textFormat: Text.PlainText
                                                text: !win.upstreamRendered ? (backend.selectedUpstream.symptom || "") : ""
                                                wrapMode: Text.Wrap
                                                lineHeight: 1.32
                                                color: theme.foreground
                                            }

                                            Label {
                                                visible: !!(backend.selectedUpstream.cause && backend.selectedUpstream.cause !== "")
                                                text: qsTr("CAUSE")
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(10)
                                                font.weight: Font.Medium
                                                font.letterSpacing: 1.0
                                                color: win.mutedColor
                                            }
                                            Label {
                                                visible: win.upstreamRendered && !!(backend.selectedUpstream.cause && backend.selectedUpstream.cause !== "")
                                                Layout.fillWidth: true
                                                textFormat: Text.RichText
                                                text: (win.upstreamRendered && backend.selectedUpstream.cause)
                                                    ? backend.renderMarkdown(backend.selectedUpstream.cause, win.markdownPalette)
                                                    : ""
                                                onLinkActivated: function(link) { win.openSafeExternalLink(link) }
                                                wrapMode: Text.Wrap
                                                lineHeight: 1.32
                                                color: theme.foreground
                                            }
                                            Label {
                                                visible: !win.upstreamRendered && !!(backend.selectedUpstream.cause && backend.selectedUpstream.cause !== "")
                                                Layout.fillWidth: true
                                                textFormat: Text.PlainText
                                                text: !win.upstreamRendered ? (backend.selectedUpstream.cause || "") : ""
                                                wrapMode: Text.Wrap
                                                lineHeight: 1.32
                                                color: theme.foreground
                                            }

                                            Label {
                                                visible: !!(backend.selectedUpstream.auditNote && backend.selectedUpstream.auditNote !== "")
                                                text: qsTr("AUDIT NOTE")
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(10)
                                                font.weight: Font.Medium
                                                font.letterSpacing: 1.0
                                                color: win.infoColor
                                            }
                                            Label {
                                                visible: win.upstreamRendered && !!(backend.selectedUpstream.auditNote && backend.selectedUpstream.auditNote !== "")
                                                Layout.fillWidth: true
                                                textFormat: Text.RichText
                                                text: (win.upstreamRendered && backend.selectedUpstream.auditNote)
                                                    ? backend.renderMarkdown(backend.selectedUpstream.auditNote, win.markdownPalette)
                                                    : ""
                                                onLinkActivated: function(link) { win.openSafeExternalLink(link) }
                                                wrapMode: Text.Wrap
                                                lineHeight: 1.32
                                                color: theme.foreground
                                            }
                                            Label {
                                                visible: !win.upstreamRendered && !!(backend.selectedUpstream.auditNote && backend.selectedUpstream.auditNote !== "")
                                                Layout.fillWidth: true
                                                textFormat: Text.PlainText
                                                text: !win.upstreamRendered ? (backend.selectedUpstream.auditNote || "") : ""
                                                wrapMode: Text.Wrap
                                                lineHeight: 1.32
                                                color: theme.foreground
                                            }

                                            Label {
                                                text: qsTr("FIX")
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(10)
                                                font.weight: Font.Medium
                                                font.letterSpacing: 1.0
                                                color: win.okColor
                                            }
                                            Rectangle {
                                                Layout.fillWidth: true
                                                radius: Math.min(6, theme.radius)
                                                color: win.surfaceColor
                                                border.color: win.subtleBorder
                                                implicitHeight: (win.upstreamRendered ? fixText.implicitHeight : fixTextRaw.implicitHeight) + 16
                                                TextEdit {
                                                    id: fixText
                                                    objectName: "fixText"
                                                    anchors.fill: parent
                                                    anchors.margins: 8
                                                    visible: win.upstreamRendered
                                                    readOnly: true
                                                    selectByMouse: true
                                                    wrapMode: TextEdit.Wrap
                                                    textFormat: TextEdit.RichText
                                                    text: win.upstreamRendered
                                                        ? backend.renderMarkdown(backend.selectedUpstream.fix || "", win.markdownPalette)
                                                        : ""
                                                    onLinkActivated: function(link) { win.openSafeExternalLink(link) }
                                                    color: theme.foreground
                                                    font.family: theme.fontFamily
                                                    font.pixelSize: win.px(11)
                                                }
                                                TextEdit {
                                                    id: fixTextRaw
                                                    objectName: "fixTextRaw"
                                                    anchors.fill: parent
                                                    anchors.margins: 8
                                                    visible: !win.upstreamRendered
                                                    readOnly: true
                                                    selectByMouse: true
                                                    wrapMode: TextEdit.Wrap
                                                    textFormat: TextEdit.PlainText
                                                    text: !win.upstreamRendered ? (backend.selectedUpstream.fix || "") : ""
                                                    color: theme.foreground
                                                    font.family: theme.fontFamily
                                                    font.pixelSize: win.px(11)
                                                }
                                            }

                                            Label {
                                                visible: !!(backend.selectedUpstream.verify && backend.selectedUpstream.verify !== "")
                                                text: qsTr("VERIFY")
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(10)
                                                font.weight: Font.Medium
                                                font.letterSpacing: 1.0
                                                color: win.mutedColor
                                            }
                                            Label {
                                                visible: win.upstreamRendered && !!(backend.selectedUpstream.verify && backend.selectedUpstream.verify !== "")
                                                Layout.fillWidth: true
                                                textFormat: Text.RichText
                                                text: (win.upstreamRendered && backend.selectedUpstream.verify)
                                                    ? backend.renderMarkdown(backend.selectedUpstream.verify, win.markdownPalette)
                                                    : ""
                                                onLinkActivated: function(link) { win.openSafeExternalLink(link) }
                                                wrapMode: Text.Wrap
                                                lineHeight: 1.32
                                                color: theme.foreground
                                            }
                                            Label {
                                                visible: !win.upstreamRendered && !!(backend.selectedUpstream.verify && backend.selectedUpstream.verify !== "")
                                                Layout.fillWidth: true
                                                textFormat: Text.PlainText
                                                text: !win.upstreamRendered ? (backend.selectedUpstream.verify || "") : ""
                                                wrapMode: Text.Wrap
                                                lineHeight: 1.32
                                                color: theme.foreground
                                            }

                                            Label {
                                                visible: !!(backend.selectedUpstream.sources && backend.selectedUpstream.sources.length > 0)
                                                text: qsTr("SOURCES")
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(10)
                                                font.weight: Font.Medium
                                                font.letterSpacing: 1.0
                                                color: win.mutedColor
                                            }
                                            ColumnLayout {
                                                Layout.fillWidth: true
                                                visible: !!(backend.selectedUpstream.sources && backend.selectedUpstream.sources.length > 0)
                                                spacing: 3
                                                Repeater {
                                                    model: backend.selectedUpstream.sources || []
                                                    delegate: Label {
                                                        required property string modelData
                                                        Layout.fillWidth: true
                                                        text: modelData
                                                        textFormat: Text.PlainText
                                                        wrapMode: Text.WrapAnywhere
                                                        font.pixelSize: win.px(10.5)
                                                        color: win.mutedColor
                                                    }
                                                }
                                            }
                                        }

                                        // Skill doc or Asset body
                                        Rectangle {
                                            Layout.fillWidth: true
                                            visible: backend.selectedUpstream.kind === "skill" || backend.selectedUpstream.kind === "asset"
                                            radius: Math.min(6, theme.radius)
                                            color: win.surfaceColor
                                            border.color: win.subtleBorder
                                            implicitHeight: (win.upstreamRendered ? bodyPreview.implicitHeight : bodyPreviewRaw.implicitHeight) + 16

                                            TextEdit {
                                                id: bodyPreview
                                                objectName: "bodyPreview"
                                                anchors.fill: parent
                                                anchors.margins: 8
                                                visible: win.upstreamRendered
                                                readOnly: true
                                                selectByMouse: true
                                                wrapMode: TextEdit.Wrap
                                                textFormat: TextEdit.RichText
                                                text: {
                                                    if (!win.upstreamRendered)
                                                        return ""
                                                    var raw = backend.selectedUpstream.body || ""
                                                    return backend.selectedUpstream.kind === "asset"
                                                        ? backend.renderAssetBody(raw, backend.selectedUpstream.slug || backend.selectedUpstream.title || "", win.markdownPalette)
                                                        : backend.renderMarkdown(raw, win.markdownPalette)
                                                }
                                                onLinkActivated: function(link) { win.openSafeExternalLink(link) }
                                                color: theme.foreground
                                                font.family: theme.fontFamily
                                                font.pixelSize: win.px(11)
                                            }

                                            TextEdit {
                                                id: bodyPreviewRaw
                                                objectName: "bodyPreviewRaw"
                                                anchors.fill: parent
                                                anchors.margins: 8
                                                visible: !win.upstreamRendered
                                                readOnly: true
                                                selectByMouse: true
                                                wrapMode: TextEdit.Wrap
                                                textFormat: TextEdit.PlainText
                                                text: !win.upstreamRendered ? (backend.selectedUpstream.body || "") : ""
                                                color: theme.foreground
                                                font.family: theme.fontFamily
                                                font.pixelSize: win.px(11)
                                            }
                                        }
                                    }
                                }

                                Label {
                                    Layout.fillWidth: true
                                    Layout.fillHeight: true
                                    visible: !backend.selectedUpstream.id
                                    horizontalAlignment: Text.AlignHCenter
                                    verticalAlignment: Text.AlignVCenter
                                    text: qsTr("Select an upstream record to inspect")
                                    textFormat: Text.PlainText
                                    color: win.mutedColor
                                }
                            }
                        }
                    }
                }

                // ==================== MODE 1: LOCAL (READ-WRITE SQLITE) ====================
                Item {
                    RowLayout {
                        anchors.fill: parent
                        spacing: 0

                        // Left local list pane
                        Rectangle {
                            visible: !win.compactWidth || !win.compactDetailOpen
                            Layout.preferredWidth: win.compactWidth ? win.width : 350
                            Layout.fillWidth: win.compactWidth
                            Layout.fillHeight: true
                            color: win.surfaceColor

                            ColumnLayout {
                                anchors.fill: parent
                                anchors.margins: 8
                                spacing: 6

                                RowLayout {
                                    Layout.fillWidth: true
                                    spacing: 6

                                    UiField {
                                        id: localSearchField
                                        objectName: "localSearch"
                                        Layout.fillWidth: true
                                        placeholderText: qsTr("Search local.db...")
                                        text: backend.localSearch
                                        onTextChanged: backend.localSearch = text
                                    }

                                    UiBtn {
                                        objectName: "newLocalBtn"
                                        accentFill: true
                                        enabled: backend.activePackId !== ""
                                        text: qsTr("+ New")
                                        onClicked: win.startNewLocalEntry(null, -1)
                                    }
                                }

                                // Compact 3x2 grid for all 6 kind filters
                                GridLayout {
                                    Layout.fillWidth: true
                                    columns: 3
                                    columnSpacing: 4
                                    rowSpacing: 4

                                    Repeater {
                                        model: [
                                            { key: "all", label: qsTr("All") },
                                            { key: "override", label: qsTr("Overrides") },
                                            { key: "env", label: qsTr("Env") },
                                            { key: "logbook", label: qsTr("Logbook") },
                                            { key: "device", label: qsTr("Device") },
                                            { key: "archived", label: qsTr("Archived") }
                                        ]
                                        delegate: UiBtn {
                                            required property var modelData
                                            objectName: "localFilter_" + modelData.key
                                            Layout.fillWidth: true
                                            compact: true
                                            leftPadding: 4
                                            rightPadding: 4
                                            text: modelData.label
                                            accentFill: backend.localKindFilter === modelData.key
                                            subtle: backend.localKindFilter !== modelData.key
                                            onClicked: {
                                                var nextFilter = modelData.key
                                                if (backend.localKindFilter === nextFilter)
                                                    return
                                                win.guardDirty(function() { backend.localKindFilter = nextFilter })
                                            }
                                        }
                                    }
                                }

                                Item {
                                    Layout.fillWidth: true
                                    Layout.fillHeight: true

                                    ListView {
                                        id: localList
                                        objectName: "localList"
                                        anchors.fill: parent
                                        clip: true
                                        spacing: 2
                                        model: backend.localItems
                                        ScrollBar.vertical: ScrollBar {}
                                        UiWheelScroll { targetFlickable: localList }
                                        delegate: Rectangle {
                                            id: locRow
                                            required property int index
                                            required property var modelData
                                            width: ListView.view.width
                                            height: Math.max(46, Math.round(42 * theme.textScale))
                                            radius: Math.min(4, theme.radius)
                                            color: (!win.localEditingNew && modelData.id === backend.selectedLocalId)
                                                ? win.selectedRowBg
                                                : (locRowMouse.containsMouse ? win.hoverRowBg : "transparent")
                                            border.width: (!win.localEditingNew && modelData.id === backend.selectedLocalId) ? 1 : 0
                                            border.color: Qt.rgba(theme.accent.r, theme.accent.g, theme.accent.b, 0.45)

                                            ColumnLayout {
                                                anchors.fill: parent
                                                anchors.leftMargin: 8
                                                anchors.rightMargin: 8
                                                anchors.topMargin: 4
                                                anchors.bottomMargin: 4
                                                spacing: 1

                                                Label {
                                                    Layout.fillWidth: true
                                                    text: modelData.title || ""
                                                    textFormat: Text.PlainText
                                                    elide: Text.ElideRight
                                                    font.pixelSize: win.px(11.5)
                                                    font.weight: (!win.localEditingNew && modelData.id === backend.selectedLocalId) ? Font.Medium : Font.Normal
                                                    color: theme.foreground
                                                }
                                                Label {
                                                    Layout.fillWidth: true
                                                    text: modelData.kind
                                                        + (modelData.sourceSlug ? " -> " + modelData.sourceSlug : "")
                                                        + (modelData.updatedAt ? " · " + modelData.updatedAt.slice(0, 10) : "")
                                                    textFormat: Text.PlainText
                                                    elide: Text.ElideRight
                                                    font.pixelSize: win.px(10)
                                                    color: win.mutedColor
                                                }
                                            }

                                            MouseArea {
                                                id: locRowMouse
                                                anchors.fill: parent
                                                hoverEnabled: true
                                                cursorShape: Qt.PointingHandCursor
                                                onClicked: {
                                                    var targetIdx = index
                                                    var targetId = modelData.id
                                                    win.guardDirty(function() {
                                                        localList.currentIndex = targetIdx
                                                        win.localEditingNew = false
                                                        win.draftReturnMode = -1
                                                        backend.selectLocal(targetId)
                                                        win.loadLocalEditorFromSelection()
                                                        if (win.compactWidth)
                                                            win.compactDetailOpen = true
                                                    })
                                                }
                                            }
                                        }
                                    }

                                    Label {
                                        anchors.centerIn: parent
                                        visible: localList.count === 0
                                        text: qsTr("No local entries yet. Press Ctrl+N to create one.")
                                        textFormat: Text.PlainText
                                        wrapMode: Text.Wrap
                                        width: parent.width - 24
                                        horizontalAlignment: Text.AlignHCenter
                                        color: win.mutedColor
                                    }
                                }
                            }
                        }

                        Rectangle {
                            visible: !win.compactWidth
                            Layout.preferredWidth: 1
                            Layout.fillHeight: true
                            color: win.borderColor
                            opacity: 0.5
                        }

                        // Right local read/write editor pane
                        Item {
                            visible: !win.compactWidth || win.compactDetailOpen
                            Layout.fillWidth: true
                            Layout.fillHeight: true

                            ColumnLayout {
                                anchors.fill: parent
                                anchors.margins: 12
                                spacing: 8

                                RowLayout {
                                    Layout.fillWidth: true
                                    spacing: 6

                                    UiBtn {
                                        visible: win.compactWidth
                                        subtle: true
                                        text: qsTr("Back")
                                        onClicked: win.compactDetailOpen = false
                                    }

                                    Label {
                                        Layout.fillWidth: true
                                        textFormat: Text.PlainText
                                        font.pixelSize: win.px(14)
                                        font.weight: Font.DemiBold
                                        font.letterSpacing: 0.2
                                        elide: Text.ElideRight
                                        color: theme.foreground
                                        text: win.localEditingNew
                                            ? qsTr("New Local Entry")
                                            : (win.editOriginalId !== "" ? "local:" + win.editOriginalId : qsTr("Local Editor"))
                                    }

                                    UiBtn {
                                        id: cancelLocalBtn
                                        objectName: "cancelLocalBtn"
                                        visible: win.localEditingNew || win.editDirty
                                        text: qsTr("Cancel")
                                        onClicked: win.cancelLocalEdit()
                                    }

                                    UiBtn {
                                        id: saveLocalBtn
                                        objectName: "saveLocalBtn"
                                        accentFill: true
                                        enabled: win.localEditorActive && win.editTitle.trim() !== "" && win.editBody.trim() !== ""
                                        text: qsTr("Save")
                                        onClicked: win.saveCurrentLocal()
                                    }
                                    UiBtn {
                                        objectName: "archiveLocalBtn"
                                        visible: !win.localEditingNew && win.editOriginalId !== ""
                                        enabled: win.localSelectionMatchesEditor
                                        text: win.editOriginalActive ? qsTr("Archive") : qsTr("Restore")
                                        onClicked: {
                                            if (win.localSelectionMatchesEditor) {
                                                var targetPackId = win.editPackId || backend.activePackId
                                                var targetUp = win.editUpstreamDb || backend.activeUpstreamDb
                                                var targetLoc = win.editLocalDb || backend.activeLocalDb
                                                var targetDbId = win.editOriginalDbIdentity
                                                var targetId = win.editOriginalId
                                                var nextActive = !win.editOriginalActive
                                                var capturedUpdatedAt = win.editOriginalUpdatedAt
                                                var capturedDigest = win.editOriginalDigest
                                                win.guardDirty(function(didSave) {
                                                    var useCur = (didSave === true
                                                                  && win.editOriginalId === targetId
                                                                  && win.editOriginalDbIdentity === targetDbId
                                                                  && (win.editPackId || backend.activePackId) === targetPackId)
                                                    var updAt = useCur ? win.editOriginalUpdatedAt : capturedUpdatedAt
                                                    var dig = useCur ? win.editOriginalDigest : capturedDigest
                                                    backend.setLocalActiveForPack(
                                                        targetPackId, targetUp, targetLoc, targetDbId,
                                                        targetId, nextActive, updAt, dig
                                                    )
                                                })
                                            }
                                        }
                                    }
                                    UiBtn {
                                        objectName: "deleteLocalBtn"
                                        visible: !win.localEditingNew && win.editOriginalId !== ""
                                        enabled: win.localSelectionMatchesEditor
                                        destructive: true
                                        text: qsTr("Delete")
                                        onClicked: {
                                            if (win.localSelectionMatchesEditor) {
                                                win.deleteConfirmId = win.editOriginalId
                                                win.deleteConfirmPackId = win.editPackId || backend.activePackId
                                                win.deleteConfirmUpstreamDb = win.editUpstreamDb || backend.activeUpstreamDb
                                                win.deleteConfirmLocalDb = win.editLocalDb || backend.activeLocalDb
                                                win.deleteConfirmDbIdentity = win.editOriginalDbIdentity
                                                win.deleteConfirmUpdatedAt = win.editOriginalUpdatedAt
                                                win.deleteConfirmDigest = win.editOriginalDigest
                                                deleteConfirmDialog.open()
                                            }
                                        }
                                    }
                                }

                                Label {
                                    id: editorErrorLabel
                                    objectName: "editorErrorLabel"
                                    Layout.fillWidth: true
                                    visible: backend.lastError !== ""
                                    text: backend.lastError
                                    textFormat: Text.PlainText
                                    wrapMode: Text.Wrap
                                    font.pixelSize: win.px(11)
                                    color: win.dangerColor
                                }

                                Flickable {
                                    id: localEditorFlick
                                    Layout.fillWidth: true
                                    Layout.fillHeight: true
                                    contentWidth: width
                                    contentHeight: editorForm.implicitHeight + 12
                                    clip: true
                                    ScrollBar.vertical: ScrollBar {}
                                    UiWheelScroll { targetFlickable: localEditorFlick }

                                    ColumnLayout {
                                        id: editorForm
                                        width: parent.width
                                        spacing: 8
                                        enabled: win.localEditorActive

                                        RowLayout {
                                            Layout.fillWidth: true
                                            spacing: 8

                                            UiCombo {
                                                id: localKindBox
                                                objectName: "localKindBox"
                                                Layout.preferredWidth: Math.max(150, Math.round(145 * theme.textScale), Math.ceil(implicitWidth))
                                                Layout.alignment: Qt.AlignVCenter
                                                model: ["override", "logbook", "device", "env"]
                                                currentIndex: Math.max(0, model.indexOf(win.editKind))
                                                onActivated: function(idx) {
                                                    win.editKind = model[idx]
                                                    win.editDirty = true
                                                }
                                            }

                                            UiField {
                                                id: localIdField
                                                objectName: "localIdField"
                                                Layout.fillWidth: true
                                                Layout.alignment: Qt.AlignVCenter
                                                placeholderText: qsTr("Entry ID (optional, auto-generated)")
                                                text: win.editId
                                                readOnly: !win.localEditingNew && win.editId !== ""
                                                onTextEdited: { win.editId = text; win.localIdExplicit = true; win.editDirty = true }
                                            }
                                        }

                                        UiField {
                                            id: localTitleField
                                            objectName: "localTitleField"
                                            Layout.fillWidth: true
                                            placeholderText: qsTr("Title")
                                            text: win.editTitle
                                            onTextEdited: { win.editTitle = text; win.editDirty = true }
                                        }

                                        RowLayout {
                                            Layout.fillWidth: true
                                            spacing: 8

                                            UiField {
                                                objectName: "sourceSlugField"
                                                Layout.fillWidth: true
                                                Layout.alignment: Qt.AlignVCenter
                                                placeholderText: qsTr("Linked upstream slug (optional)")
                                                text: win.editSourceSlug
                                                onTextEdited: {
                                                    win.editSourceSlug = text
                                                    win.editSourceType = (win.editOriginalSourceSlug !== "" && text.trim() === win.editOriginalSourceSlug)
                                                        ? win.editOriginalSourceType
                                                        : ""
                                                    win.editDirty = true
                                                }
                                            }

                                            UiCombo {
                                                Layout.preferredWidth: Math.max(150, Math.round(145 * theme.textScale), Math.ceil(implicitWidth))
                                                Layout.alignment: Qt.AlignVCenter
                                                model: [
                                                    { key: "", label: qsTr("Link: none") },
                                                    { key: "override", label: qsTr("Link: override") },
                                                    { key: "clone", label: qsTr("Link: clone") },
                                                    { key: "note", label: qsTr("Link: note") }
                                                ]
                                                textRole: "label"
                                                currentIndex: {
                                                    for (let i = 0; i < model.length; ++i) {
                                                        if (model[i].key === win.editRelation)
                                                            return i
                                                    }
                                                    return 0
                                                }
                                                onActivated: function(idx) {
                                                    win.editRelation = model[idx].key
                                                    win.editDirty = true
                                                }
                                            }

                                            UiBtn {
                                                visible: win.localEditorActive && win.editSourceSlug.trim() !== ""
                                                Layout.alignment: Qt.AlignVCenter
                                                text: qsTr("View Upstream")
                                                onClicked: {
                                                    var targetSlug = win.editSourceSlug
                                                    win.guardDirty(function() {
                                                        if (backend.openUpstreamBySlug(targetSlug)) {
                                                            win.mode = 0
                                                            win.compactDetailOpen = true
                                                        }
                                                    })
                                                }
                                            }
                                        }

                                        UiField {
                                            Layout.fillWidth: true
                                            visible: win.editKind === "override"
                                            placeholderText: qsTr("Supersedes (commands, tools, or slugs)")
                                            text: win.editSupersedes
                                            onTextEdited: { win.editSupersedes = text; win.editDirty = true }
                                        }

                                        RowLayout {
                                            Layout.fillWidth: true
                                            spacing: 8

                                            UiField {
                                                Layout.fillWidth: true
                                                Layout.preferredWidth: 3
                                                placeholderText: qsTr("Summary (optional)")
                                                text: win.editSummary
                                                onTextEdited: { win.editSummary = text; win.editDirty = true }
                                            }
                                            UiField {
                                                Layout.fillWidth: true
                                                Layout.preferredWidth: 2
                                                placeholderText: qsTr("Tags (space or comma separated)")
                                                text: win.editTags
                                                onTextEdited: { win.editTags = text; win.editDirty = true }
                                            }
                                        }

                                        RowLayout {
                                            Layout.fillWidth: true
                                            spacing: 6

                                            Label {
                                                Layout.fillWidth: true
                                                text: qsTr("Body (Markdown)")
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(11)
                                                font.weight: Font.Medium
                                                color: win.mutedColor
                                            }

                                            UiBtn {
                                                objectName: "localPreviewToggle"
                                                compact: true
                                                subtle: true
                                                enabled: win.localEditorActive
                                                text: win.localBodyPreviewMode ? qsTr("Edit") : qsTr("Preview")
                                                onClicked: win.localBodyPreviewMode = !win.localBodyPreviewMode
                                            }
                                        }

                                        // Cleanly framed multiline body editor (static inner placeholder so Material never floats it over the border)
                                        Rectangle {
                                            Layout.fillWidth: true
                                            Layout.minimumHeight: 200
                                            implicitHeight: Math.max(200, (win.localBodyPreviewMode ? localBodyPreview.implicitHeight : localBodyField.implicitHeight) + 16)
                                            radius: Math.min(6, theme.radius)
                                            color: win.surfaceColor
                                            border.width: (!win.localBodyPreviewMode && localBodyField.activeFocus) ? 2 : 1
                                            border.color: (!win.localBodyPreviewMode && localBodyField.activeFocus) ? theme.accent : win.subtleBorder

                                            Label {
                                                anchors.left: parent.left
                                                anchors.right: parent.right
                                                anchors.top: parent.top
                                                anchors.margins: 8
                                                visible: !win.localBodyPreviewMode && localBodyField.text.length === 0
                                                text: qsTr("Body (commands, rules, notes, or cloned guide)")
                                                textFormat: Text.PlainText
                                                wrapMode: Text.Wrap
                                                font.family: theme.fontFamily
                                                font.pixelSize: win.px(11)
                                                color: win.mutedColor
                                                opacity: 0.72
                                            }

                                            TextArea {
                                                id: localBodyField
                                                objectName: "localBodyField"
                                                anchors.fill: parent
                                                visible: !win.localBodyPreviewMode
                                                topPadding: 8
                                                bottomPadding: 8
                                                leftPadding: 8
                                                rightPadding: 8
                                                background: Item {}
                                                wrapMode: TextArea.Wrap
                                                font.family: theme.fontFamily
                                                font.pixelSize: win.px(11)
                                                color: theme.foreground
                                                text: win.editBody
                                                onTextChanged: {
                                                    if (text !== win.editBody) {
                                                        win.editBody = text
                                                        win.editDirty = true
                                                    }
                                                }
                                            }

                                            TextEdit {
                                                id: localBodyPreview
                                                objectName: "localBodyPreview"
                                                anchors.fill: parent
                                                anchors.margins: 8
                                                visible: win.localBodyPreviewMode
                                                readOnly: true
                                                selectByMouse: true
                                                wrapMode: TextEdit.Wrap
                                                textFormat: TextEdit.RichText
                                                text: win.localBodyPreviewMode ? backend.renderMarkdown(win.editBody, win.markdownPalette) : ""
                                                onLinkActivated: function(link) { win.openSafeExternalLink(link) }
                                                color: theme.foreground
                                                font.family: theme.fontFamily
                                                font.pixelSize: win.px(11)
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }

                // ==================== MODE 2: MAINTENANCE & PACKS ====================
                Item {
                    Flickable {
                        id: maintenanceFlick
                        anchors.fill: parent
                        anchors.margins: 12
                        contentWidth: width
                        contentHeight: maintCol.implicitHeight + 8
                        clip: true
                        ScrollBar.vertical: ScrollBar {}
                        UiWheelScroll { targetFlickable: maintenanceFlick }

                        ColumnLayout {
                            id: maintCol
                            width: parent.width
                            spacing: 10

                            GridLayout {
                                Layout.fillWidth: true
                                columns: win.compactWidth ? 1 : 2
                                columnSpacing: 8
                                rowSpacing: 8

                                // Upstream DB card
                                Rectangle {
                                    Layout.fillWidth: true
                                    Layout.fillHeight: true
                                    radius: Math.min(6, theme.radius)
                                    color: win.surfaceColor
                                    border.color: win.subtleBorder
                                    implicitHeight: upCard.implicitHeight + 20

                                    ColumnLayout {
                                        id: upCard
                                        anchors.fill: parent
                                        anchors.margins: 10
                                        spacing: 5

                                        RowLayout {
                                            Layout.fillWidth: true
                                            Label {
                                                Layout.fillWidth: true
                                                text: qsTr("Upstream Store (Read-Only)")
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(12)
                                                font.weight: Font.DemiBold
                                                font.letterSpacing: 0.2
                                                color: theme.foreground
                                            }
                                            UiBtn {
                                                compact: true
                                                subtle: true
                                                visible: !!(backend.packStatus.upstreamSha256 && backend.packStatus.upstreamSha256 !== "")
                                                text: qsTr("Copy SHA")
                                                onClicked: backend.copyToClipboard(backend.packStatus.upstreamSha256)
                                            }
                                        }
                                        Label {
                                            Layout.fillWidth: true
                                            textFormat: Text.PlainText
                                            wrapMode: Text.WrapAnywhere
                                            font.pixelSize: win.px(10.5)
                                            color: win.mutedColor
                                            text: backend.packStatus.upstreamPath || qsTr("Not configured")
                                        }
                                        Label {
                                            Layout.fillWidth: true
                                            textFormat: Text.PlainText
                                            font.pixelSize: win.px(11)
                                            color: theme.foreground
                                            text: qsTr("Integrity: %1 · Corpus: %2 · Skills: %3 · Assets: %4")
                                                .arg(backend.packStatus.upstreamIntegrityOk ? "ok" : "FAIL")
                                                .arg(backend.packStatus.corpusCount || 0)
                                                .arg(backend.packStatus.skillCount || 0)
                                                .arg(backend.packStatus.assetCount || 0)
                                        }
                                        Label {
                                            Layout.fillWidth: true
                                            textFormat: Text.PlainText
                                            font.pixelSize: win.px(10.5)
                                            font.family: theme.fontFamily
                                            color: win.mutedColor
                                            elide: Text.ElideMiddle
                                            text: "SHA-256: " + (backend.packStatus.upstreamSha256 || "n/a")
                                        }
                                        Label {
                                            Layout.fillWidth: true
                                            visible: !!(backend.packStatus.corpusSha256 && backend.packStatus.corpusSha256 !== "")
                                            textFormat: Text.PlainText
                                            font.pixelSize: win.px(10.5)
                                            font.family: theme.fontFamily
                                            color: win.mutedColor
                                            elide: Text.ElideMiddle
                                            text: "Corpus SHA-256: " + (backend.packStatus.corpusSha256 || "")
                                        }
                                        Label {
                                            Layout.fillWidth: true
                                            textFormat: Text.PlainText
                                            font.pixelSize: win.px(10.5)
                                            color: win.mutedColor
                                            text: qsTr("Commit: %1 · Built: %2 · Update: %3")
                                                .arg((backend.packStatus.gitCommit || "n/a").slice(0, 10))
                                                .arg(backend.packStatus.builtAt || "n/a")
                                                .arg(backend.packStatus.updateState || "unchecked")
                                        }
                                        Label {
                                            Layout.fillWidth: true
                                            visible: !!(backend.packStatus.productVersion || backend.packStatus.omarchyVersion)
                                            textFormat: Text.PlainText
                                            font.pixelSize: win.px(10.5)
                                            color: win.mutedColor
                                            text: qsTr("Version: %1").arg(backend.packStatus.productVersion || backend.packStatus.omarchyVersion || "")
                                        }
                                    }
                                }

                                // Local DB + Install card
                                Rectangle {
                                    Layout.fillWidth: true
                                    Layout.fillHeight: true
                                    radius: Math.min(6, theme.radius)
                                    color: win.surfaceColor
                                    border.color: win.subtleBorder
                                    implicitHeight: locCard.implicitHeight + 20

                                    ColumnLayout {
                                        id: locCard
                                        anchors.fill: parent
                                        anchors.margins: 10
                                        spacing: 5

                                        Label {
                                            text: qsTr("Local Store (Read-Write) & Install")
                                            textFormat: Text.PlainText
                                            font.pixelSize: win.px(12)
                                            font.weight: Font.DemiBold
                                            font.letterSpacing: 0.2
                                            color: theme.foreground
                                        }
                                        Label {
                                            Layout.fillWidth: true
                                            textFormat: Text.PlainText
                                            wrapMode: Text.WrapAnywhere
                                            font.pixelSize: win.px(10.5)
                                            color: win.mutedColor
                                            text: backend.packStatus.localPath || qsTr("Not configured")
                                        }
                                        Label {
                                            Layout.fillWidth: true
                                            textFormat: Text.PlainText
                                            wrapMode: Text.Wrap
                                            font.pixelSize: win.px(11)
                                            color: theme.foreground
                                            text: qsTr("Overrides: %1 · Device: %2 · Env: %3 · Logbook: %4 · Linked: %5 · Archived: %6")
                                                .arg(backend.packStatus.overrideCount || 0)
                                                .arg(backend.packStatus.deviceCount || 0)
                                                .arg(backend.packStatus.envCount || 0)
                                                .arg(backend.packStatus.logbookCount || 0)
                                                .arg(backend.packStatus.linkedCount || 0)
                                                .arg(backend.packStatus.archivedCount || 0)
                                        }
                                        Label {
                                            Layout.fillWidth: true
                                            textFormat: Text.PlainText
                                            font.pixelSize: win.px(11)
                                            color: theme.foreground
                                            text: qsTr("Skill routers: %1 / %2")
                                                .arg(backend.packStatus.routersInstalled || 0)
                                                .arg(backend.packStatus.routersExpected || 0)
                                                + (backend.packStatus.missingRouters ? " (" + backend.packStatus.missingRouters + ")" : "")
                                        }
                                    }
                                }
                            }

                            // Maintenance actions
                            Flow {
                                Layout.fillWidth: true
                                spacing: 6

                                UiBtn {
                                    objectName: "verifyHashBtn"
                                    enabled: !backend.busy
                                    text: qsTr("Calculate SHA-256 & Check Integrity")
                                    onClicked: backend.runVerifyHash()
                                }
                                UiBtn {
                                    objectName: "checkUpdatesBtn"
                                    enabled: !backend.busy
                                    accentFill: true
                                    text: qsTr("Check Upstream Updates")
                                    onClicked: backend.runCheckUpdates()
                                }
                                UiBtn {
                                    objectName: "rebuildApplyBtn"
                                    enabled: !backend.busy
                                    text: qsTr("Rebuild & Apply")
                                    onClicked: win.askMaintConfirm(
                                        "rebuild",
                                        qsTr("Rebuild and apply upstream.db?"),
                                        qsTr("This rebuilds upstream.db from the local repository and updates user skill symlinks. Your local.db entries are preserved."),
                                        ""
                                    )
                                }
                                UiBtn {
                                    objectName: "pullRebuildBtn"
                                    enabled: !backend.busy
                                    text: qsTr("Pull & Rebuild")
                                    onClicked: win.askMaintConfirm(
                                        "pull-rebuild",
                                        qsTr("Pull upstream commits and rebuild?"),
                                        qsTr("This runs git pull --ff-only in the pack repository, rebuilds upstream.db, and refreshes user skill symlinks. Your local.db entries are preserved."),
                                        ""
                                    )
                                }
                                UiBtn {
                                    objectName: "discoverSaveBtn"
                                    enabled: !backend.busy
                                    text: qsTr("Refresh Device Snapshot")
                                    onClicked: win.askMaintConfirm(
                                        "discover",
                                        qsTr("Refresh host device snapshot?"),
                                        qsTr("This inspects host hardware and OS info (read-only) and overwrites local:host-snapshot in local.db."),
                                        ""
                                    )
                                }
                                UiBtn {
                                    objectName: "installRoutersBtn"
                                    enabled: !backend.busy
                                    text: qsTr("Install Skill Routers")
                                    onClicked: win.askMaintConfirm(
                                        "install-routers",
                                        qsTr("Install skill routers?"),
                                        qsTr("This runs install.sh to update the pack CLI and user skill symlinks. Your local.db and system files are never modified."),
                                        ""
                                    )
                                }
                                UiBtn {
                                    enabled: !backend.busy
                                    text: qsTr("+ Register Pack")
                                    onClicked: addPackDialog.open()
                                }
                            }

                            // Registered packs list
                            Rectangle {
                                Layout.fillWidth: true
                                radius: Math.min(6, theme.radius)
                                color: win.surfaceColor
                                border.color: win.subtleBorder
                                implicitHeight: packsCol.implicitHeight + 20

                                ColumnLayout {
                                    id: packsCol
                                    anchors.fill: parent
                                    anchors.margins: 10
                                    spacing: 6

                                    Label {
                                        text: qsTr("Registered Opinionated AI Packs (%1)").arg(backend.packs.length)
                                        textFormat: Text.PlainText
                                        font.pixelSize: win.px(12)
                                        font.weight: Font.DemiBold
                                        font.letterSpacing: 0.2
                                        color: theme.foreground
                                    }

                                    Repeater {
                                        model: backend.packs
                                        delegate: RowLayout {
                                            required property var modelData
                                            Layout.fillWidth: true
                                            spacing: 8

                                            Label {
                                                Layout.fillWidth: true
                                                textFormat: Text.PlainText
                                                elide: Text.ElideRight
                                                color: theme.foreground
                                                text: modelData.name + " (" + modelData.id + ")  ·  " + modelData.upstreamDb
                                            }
                                            UiBtn {
                                                compact: true
                                                subtle: true
                                                enabled: modelData.id !== backend.activePackId
                                                text: modelData.id === backend.activePackId ? qsTr("Active") : qsTr("Switch")
                                                onClicked: {
                                                    var pid = modelData.id
                                                    win.guardDirty(function() { backend.selectPack(pid) })
                                                }
                                            }
                                            UiBtn {
                                                compact: true
                                                subtle: true
                                                destructive: true
                                                visible: backend.packs.length > 1
                                                text: qsTr("Remove")
                                                onClicked: win.askMaintConfirm(
                                                    "remove-pack",
                                                    qsTr("Remove registered pack?"),
                                                    qsTr("Unregister %1 from Opinionated AI's pack list? No database files on disk will be deleted.").arg(modelData.name),
                                                    modelData.id
                                                )
                                            }
                                        }
                                    }
                                }
                            }

                            // Live backend command output log
                            Rectangle {
                                Layout.fillWidth: true
                                Layout.minimumHeight: 150
                                radius: Math.min(6, theme.radius)
                                color: win.surfaceColor
                                border.color: win.subtleBorder
                                implicitHeight: Math.max(150, logCol.implicitHeight + 20)

                                ColumnLayout {
                                    id: logCol
                                    anchors.fill: parent
                                    anchors.margins: 10
                                    spacing: 6

                                    RowLayout {
                                        Layout.fillWidth: true
                                        Label {
                                            Layout.fillWidth: true
                                            textFormat: Text.PlainText
                                            font.pixelSize: win.px(12)
                                            font.weight: Font.DemiBold
                                            font.letterSpacing: 0.2
                                            color: theme.foreground
                                            text: backend.busy
                                                ? qsTr("Running: %1...").arg(backend.busyAction)
                                                : qsTr("Backend Output")
                                        }
                                        UiBtn {
                                            compact: true
                                            subtle: true
                                            text: qsTr("Clear")
                                            onClicked: backend.clearLog()
                                        }
                                    }

                                    TextEdit {
                                        Layout.fillWidth: true
                                        readOnly: true
                                        selectByMouse: true
                                        wrapMode: TextEdit.Wrap
                                        textFormat: TextEdit.PlainText
                                        font.family: theme.fontFamily
                                        font.pixelSize: win.px(11)
                                        color: theme.foreground
                                        text: backend.maintenanceLog !== ""
                                            ? backend.maintenanceLog
                                            : qsTr("Run a check or rebuild action to see output here.")
                                    }
                                }
                            }
                        }
                    }
                }

                // ==================== MODE 3: SKILLS AUDIT & OBSERVED ====================
                Item {
                    id: auditView
                    objectName: "auditView"

                    readonly property var summaryObj: backend.auditReport.summary || ({})
                    readonly property var auditSkillsList: win.filteredAuditSkills()
                    readonly property var selectedAuditSkill: (win.selectedAuditSkillIdx >= 0 && win.selectedAuditSkillIdx < auditSkillsList.length)
                        ? auditSkillsList[win.selectedAuditSkillIdx] : null
                    readonly property var driftList: win.driftEntries()
                    readonly property var selectedDriftItem: (win.selectedDriftIdx >= 0 && win.selectedDriftIdx < driftList.length)
                        ? driftList[win.selectedDriftIdx] : null
                    readonly property var selectedFileDiffs: (selectedDriftItem && selectedDriftItem.file_diffs) ? selectedDriftItem.file_diffs : []
                    readonly property var selectedFileDiff: (win.selectedDriftFileIdx >= 0 && win.selectedDriftFileIdx < selectedFileDiffs.length)
                        ? selectedFileDiffs[win.selectedDriftFileIdx] : null

                    ColumnLayout {
                        anchors.fill: parent
                        spacing: 0

                        // Compact action + sub-tab toolbar
                        Rectangle {
                            Layout.fillWidth: true
                            Layout.preferredHeight: auditBarRow.implicitHeight + 12
                            color: win.surfaceColor

                            RowLayout {
                                id: auditBarRow
                                anchors.fill: parent
                                anchors.leftMargin: 12
                                anchors.rightMargin: 12
                                anchors.topMargin: 6
                                anchors.bottomMargin: 6
                                spacing: 6

                                UiBtn {
                                    objectName: "auditScanBtn"
                                    compact: true
                                    accentFill: backend.auditReport.summary === undefined
                                    enabled: !backend.auditBusy && !backend.busy
                                    text: qsTr("Scan Skills")
                                    onClicked: backend.runSkillAudit()
                                }
                                UiBtn {
                                    objectName: "syncObservedBtn"
                                    compact: true
                                    enabled: !backend.auditBusy && !backend.busy
                                    text: qsTr("Sync Mirror")
                                    onClicked: win.askAuditConfirm(
                                        "sync-observed",
                                        qsTr("Sync observed skills mirror?"),
                                        qsTr("This indexes read-only snapshots of installed harness skills into the headless installed-skills database. No files or harness directories are modified.")
                                    )
                                }
                                UiBtn {
                                    objectName: "checkDriftBtn"
                                    compact: true
                                    enabled: !backend.auditBusy && !backend.busy
                                    text: qsTr("Check Drift")
                                    onClicked: {
                                        win.auditSubTab = 1
                                        backend.runDiffObserved()
                                    }
                                }
                                UiBtn {
                                    objectName: "newUserPackBtn"
                                    compact: true
                                    enabled: !backend.auditBusy && !backend.busy
                                    text: qsTr("+ New Pack")
                                    onClicked: newPackDialog.open()
                                }
                                UiBtn {
                                    objectName: "openObservedPackBtn"
                                    compact: true
                                    visible: backend.observedPackRegistered
                                    enabled: !backend.auditBusy && !backend.busy
                                    text: qsTr("Open Observed Pack")
                                    onClicked: {
                                        win.guardDirty(function() {
                                            if (backend.openObservedSkill("")) {
                                                win.mode = 0
                                                win.compactDetailOpen = false
                                            }
                                        })
                                    }
                                }

                                Item { Layout.fillWidth: true }

                                // Compact sub-tab switcher
                                Repeater {
                                    model: [
                                        { idx: 0, obj: "auditSubSkills", label: qsTr("Skills") },
                                        { idx: 1, obj: "auditSubDrift", label: qsTr("Observed Drift") },
                                        { idx: 2, obj: "auditSubCleanup", label: qsTr("Cleanup") }
                                    ]
                                    delegate: UiBtn {
                                        required property var modelData
                                        objectName: modelData.obj
                                        compact: true
                                        accentFill: win.auditSubTab === modelData.idx
                                        subtle: win.auditSubTab !== modelData.idx
                                        text: modelData.label
                                        onClicked: win.auditSubTab = modelData.idx
                                    }
                                }
                            }
                        }

                        Rectangle { Layout.fillWidth: true; Layout.preferredHeight: 1; color: win.borderColor; opacity: 0.35 }

                        // Compact KPI summary strip
                        Rectangle {
                            Layout.fillWidth: true
                            Layout.preferredHeight: auditSummaryRow.implicitHeight + 10
                            color: theme.background

                            RowLayout {
                                id: auditSummaryRow
                                anchors.fill: parent
                                anchors.leftMargin: 12
                                anchors.rightMargin: 12
                                anchors.topMargin: 5
                                anchors.bottomMargin: 5
                                spacing: 14

                                Label {
                                    textFormat: Text.PlainText
                                    font.pixelSize: win.px(11)
                                    color: theme.foreground
                                    text: qsTr("Active FM: ~%1 tok (%2 B)")
                                        .arg(auditView.summaryObj.active_session_frontmatter_tokens || 0)
                                        .arg(auditView.summaryObj.active_session_frontmatter_bytes || 0)
                                }
                                Label {
                                    textFormat: Text.PlainText
                                    font.pixelSize: win.px(11)
                                    color: theme.accent
                                    text: qsTr("Reclaimable: ~%1 tok")
                                        .arg(auditView.summaryObj.reclaimable_user_frontmatter_tokens || 0)
                                }
                                Label {
                                    textFormat: Text.PlainText
                                    font.pixelSize: win.px(11)
                                    color: win.mutedColor
                                    text: qsTr("Baseline: ~%1 tok")
                                        .arg(auditView.summaryObj.baseline_non_reclaimable_frontmatter_tokens || 0)
                                }
                                Label {
                                    textFormat: Text.PlainText
                                    font.pixelSize: win.px(11)
                                    color: win.mutedColor
                                    text: qsTr("Unique: %1 · Locations: %2 · Broken: %3 · Caches skipped: %4")
                                        .arg(auditView.summaryObj.unique_skills || 0)
                                        .arg(auditView.summaryObj.total_install_locations || 0)
                                        .arg(auditView.summaryObj.broken_symlink_count || 0)
                                        .arg(auditView.summaryObj.excluded_cache_entries || 0)
                                }
                                Item { Layout.fillWidth: true }
                            }
                        }

                        // Override review banner when upstream/installed drift affects active overrides
                        Rectangle {
                            Layout.fillWidth: true
                            visible: (backend.observedDiff.override_review_needed_count || 0) > 0
                            Layout.preferredHeight: ovBannerRow.implicitHeight + 8
                            color: Qt.rgba(win.warnColor.r, win.warnColor.g, win.warnColor.b, 0.16)

                            RowLayout {
                                id: ovBannerRow
                                anchors.fill: parent
                                anchors.leftMargin: 12
                                anchors.rightMargin: 12
                                anchors.topMargin: 4
                                anchors.bottomMargin: 4
                                spacing: 8

                                Label {
                                    Layout.fillWidth: true
                                    textFormat: Text.PlainText
                                    font.pixelSize: win.px(11)
                                    font.weight: Font.Medium
                                    color: theme.foreground
                                    text: qsTr("%1 observed skill(s) with active overrides changed or vanished on disk.")
                                        .arg(backend.observedDiff.override_review_needed_count || 0)
                                }
                                UiBtn {
                                    compact: true
                                    visible: win.auditSubTab !== 1
                                    text: qsTr("Review Drift")
                                    onClicked: win.auditSubTab = 1
                                }
                            }
                        }

                        // Inline audit error bar if any
                        Rectangle {
                            Layout.fillWidth: true
                            visible: backend.auditError !== ""
                            Layout.preferredHeight: auditErrLbl.implicitHeight + 8
                            color: Qt.rgba(win.dangerColor.r, win.dangerColor.g, win.dangerColor.b, 0.14)

                            Label {
                                id: auditErrLbl
                                anchors.fill: parent
                                anchors.leftMargin: 12
                                anchors.rightMargin: 12
                                anchors.topMargin: 4
                                anchors.bottomMargin: 4
                                wrapMode: Text.Wrap
                                textFormat: Text.PlainText
                                font.pixelSize: win.px(11)
                                color: win.dangerColor
                                text: backend.auditError
                            }
                        }

                        Rectangle { Layout.fillWidth: true; Layout.preferredHeight: 1; color: win.borderColor; opacity: 0.35 }

                        StackLayout {
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            currentIndex: win.auditSubTab

                            // -------- Audit Sub-view 0: 4-Tier Skills Explorer --------
                            RowLayout {
                                spacing: 0

                                // Left filter + skill list
                                Rectangle {
                                    Layout.preferredWidth: win.compactWidth ? 260 : 340
                                    Layout.fillHeight: true
                                    color: win.surfaceColor

                                    ColumnLayout {
                                        anchors.fill: parent
                                        anchors.margins: 8
                                        spacing: 6

                                        UiField {
                                            id: auditSearchField
                                            objectName: "auditSearchField"
                                            Layout.fillWidth: true
                                            placeholderText: qsTr("Filter audited skills...")
                                            text: win.auditSearch
                                            onTextEdited: {
                                                win.auditSearch = text
                                                win.selectedAuditSkillIdx = 0
                                            }
                                        }

                                        Flow {
                                            Layout.fillWidth: true
                                            spacing: 4

                                            Repeater {
                                                model: [
                                                    { key: "all", label: qsTr("All") },
                                                    { key: "user-actionable", label: qsTr("User") },
                                                    { key: "os-stock", label: qsTr("OS Stock") },
                                                    { key: "vendor-builtin", label: qsTr("Vendor") },
                                                    { key: "plugin-managed", label: qsTr("Plugin") },
                                                    { key: "managed-opinionated", label: qsTr("Managed") },
                                                    { key: "broken-symlink", label: qsTr("Broken") }
                                                ]
                                                delegate: UiBtn {
                                                    required property var modelData
                                                    compact: true
                                                    accentFill: win.auditTierFilter === modelData.key
                                                    subtle: win.auditTierFilter !== modelData.key
                                                    text: modelData.label
                                                    onClicked: {
                                                        win.auditTierFilter = modelData.key
                                                        win.selectedAuditSkillIdx = 0
                                                    }
                                                }
                                            }
                                        }

                                        ListView {
                                            id: auditSkillList
                                            objectName: "auditSkillList"
                                            Layout.fillWidth: true
                                            Layout.fillHeight: true
                                            clip: true
                                            spacing: 3
                                            model: auditView.auditSkillsList
                                            ScrollBar.vertical: ScrollBar {}
                                            UiWheelScroll { targetFlickable: auditSkillList }

                                            delegate: Rectangle {
                                                required property var modelData
                                                required property int index
                                                width: auditSkillList.width - 4
                                                implicitHeight: skRow.implicitHeight + 10
                                                radius: Math.min(4, theme.radius)
                                                color: index === win.selectedAuditSkillIdx ? win.selectedRowBg : "transparent"
                                                border.width: index === win.selectedAuditSkillIdx ? 1 : 0
                                                border.color: win.subtleBorder

                                                MouseArea {
                                                    anchors.fill: parent
                                                    onClicked: win.selectedAuditSkillIdx = index
                                                }

                                                ColumnLayout {
                                                    id: skRow
                                                    anchors.fill: parent
                                                    anchors.margins: 5
                                                    spacing: 2

                                                    RowLayout {
                                                        Layout.fillWidth: true
                                                        spacing: 6

                                                        Rectangle {
                                                            Layout.preferredWidth: 7
                                                            Layout.preferredHeight: 7
                                                            radius: 3.5
                                                            color: win.tierColor(modelData.tier)
                                                        }
                                                        Label {
                                                            Layout.fillWidth: true
                                                            textFormat: Text.PlainText
                                                            elide: Text.ElideRight
                                                            font.pixelSize: win.px(11.5)
                                                            font.weight: Font.DemiBold
                                                            color: theme.foreground
                                                            text: modelData.name || ""
                                                        }
                                                        Label {
                                                            textFormat: Text.PlainText
                                                            font.pixelSize: win.px(10)
                                                            color: win.tierColor(modelData.tier)
                                                            text: win.tierLabel(modelData.tier)
                                                        }
                                                    }
                                                    Label {
                                                        Layout.fillWidth: true
                                                        textFormat: Text.PlainText
                                                        elide: Text.ElideRight
                                                        font.pixelSize: win.px(10)
                                                        color: win.mutedColor
                                                        text: qsTr("%1 · %2 loc · ~%3 fm / %4 tot tok")
                                                            .arg(modelData.primary_tool || "")
                                                            .arg((modelData.locations || []).length)
                                                            .arg(modelData.frontmatter_tokens || 0)
                                                            .arg(modelData.total_tokens || 0)
                                                    }
                                                }
                                            }
                                        }

                                        Label {
                                            Layout.fillWidth: true
                                            visible: auditView.auditSkillsList.length === 0
                                            textFormat: Text.PlainText
                                            font.pixelSize: win.px(11)
                                            color: win.mutedColor
                                            text: backend.auditReport.summary === undefined
                                                ? qsTr("Click Scan Skills to inspect installed harness skills.")
                                                : qsTr("No matching skills in this filter.")
                                        }
                                    }
                                }

                                Rectangle { Layout.fillHeight: true; Layout.preferredWidth: 1; color: win.borderColor; opacity: 0.35 }

                                // Right skill detail + actions
                                Flickable {
                                    id: auditDetailFlick
                                    Layout.fillWidth: true
                                    Layout.fillHeight: true
                                    contentWidth: width
                                    contentHeight: skDetailCol.implicitHeight + 20
                                    clip: true
                                    ScrollBar.vertical: ScrollBar {}
                                    UiWheelScroll { targetFlickable: auditDetailFlick }

                                    ColumnLayout {
                                        id: skDetailCol
                                        anchors.left: parent.left
                                        anchors.right: parent.right
                                        anchors.top: parent.top
                                        anchors.margins: 12
                                        spacing: 8

                                        Label {
                                            visible: auditView.selectedAuditSkill === null
                                            textFormat: Text.PlainText
                                            font.pixelSize: win.px(12)
                                            color: win.mutedColor
                                            text: qsTr("Select an audited skill to view details, locations, and import options.")
                                        }

                                        ColumnLayout {
                                            id: skDetailInner
                                            visible: auditView.selectedAuditSkill !== null
                                            Layout.fillWidth: true
                                            spacing: 8

                                            readonly property var sk: auditView.selectedAuditSkill || ({})

                                            RowLayout {
                                                Layout.fillWidth: true
                                                spacing: 8

                                                Label {
                                                    Layout.fillWidth: true
                                                    textFormat: Text.PlainText
                                                    font.pixelSize: win.px(15)
                                                    font.weight: Font.DemiBold
                                                    color: theme.foreground
                                                    elide: Text.ElideRight
                                                    text: skDetailInner.sk.name || ""
                                                }
                                                Rectangle {
                                                    radius: Math.min(4, theme.radius)
                                                    color: "transparent"
                                                    border.color: win.tierColor(skDetailInner.sk.tier)
                                                    border.width: 1
                                                    implicitWidth: tierPillLbl.implicitWidth + 12
                                                    implicitHeight: tierPillLbl.implicitHeight + 6
                                                    Label {
                                                        id: tierPillLbl
                                                        anchors.centerIn: parent
                                                        textFormat: Text.PlainText
                                                        font.pixelSize: win.px(10)
                                                        color: win.tierColor(skDetailInner.sk.tier)
                                                        text: win.tierLabel(skDetailInner.sk.tier)
                                                    }
                                                }
                                            }

                                            Label {
                                                Layout.fillWidth: true
                                                visible: !!(skDetailInner.sk.description && skDetailInner.sk.description !== "")
                                                wrapMode: Text.Wrap
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(11.5)
                                                color: theme.foreground
                                                text: backend.formatDisplayText(skDetailInner.sk.description || "")
                                            }

                                            Label {
                                                Layout.fillWidth: true
                                                wrapMode: Text.WrapAnywhere
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(10.5)
                                                color: win.mutedColor
                                                text: qsTr("Path: %1").arg(skDetailInner.sk.resolved_dir ? backend.formatDisplayPath(skDetailInner.sk.resolved_dir) : "n/a")
                                            }

                                            Label {
                                                Layout.fillWidth: true
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(11)
                                                color: theme.foreground
                                                text: qsTr("Frontmatter: ~%1 tok (%2 B) · Total: ~%3 tok (%4 B) · Files: %5")
                                                    .arg(skDetailInner.sk.frontmatter_tokens || 0)
                                                    .arg(skDetailInner.sk.frontmatter_bytes || 0)
                                                    .arg(skDetailInner.sk.total_tokens || 0)
                                                    .arg(skDetailInner.sk.total_bytes || 0)
                                                    .arg(skDetailInner.sk.file_count || 0)
                                            }

                                            Flow {
                                                Layout.fillWidth: true
                                                spacing: 6

                                                UiBtn {
                                                    objectName: "importSkillBtn"
                                                    compact: true
                                                    accentFill: skDetailInner.sk.tier === "user-actionable"
                                                    enabled: !backend.auditBusy && !backend.busy
                                                        && (skDetailInner.sk.tier === "user-actionable" || skDetailInner.sk.tier === "os-stock")
                                                    text: qsTr("Import to Pack")
                                                    onClicked: win.openImportDialogForSkill(skDetailInner.sk)
                                                }
                                                UiBtn {
                                                    objectName: "openSkillInObservedBtn"
                                                    compact: true
                                                    visible: skDetailInner.sk.tier !== "managed-opinionated"
                                                        && skDetailInner.sk.tier !== "broken-symlink"
                                                        && backend.observedPackRegistered
                                                    enabled: !backend.auditBusy && !backend.busy
                                                    text: qsTr("Read & Override in Observed Pack")
                                                    onClicked: {
                                                        var ckey = skDetailInner.sk.canonical_key || ""
                                                        win.guardDirty(function() {
                                                            if (backend.openObservedSkill(ckey)) {
                                                                win.mode = 0
                                                                win.compactDetailOpen = false
                                                            }
                                                        })
                                                    }
                                                }
                                                UiBtn {
                                                    objectName: "openManagedPackBtn"
                                                    compact: true
                                                    visible: skDetailInner.sk.tier === "managed-opinionated"
                                                        && !!(skDetailInner.sk.managed_pack_id)
                                                    text: qsTr("Open Managed Pack")
                                                    onClicked: {
                                                        var mpid = skDetailInner.sk.managed_pack_id
                                                        win.guardDirty(function() {
                                                            if (backend.selectPack(mpid)) {
                                                                win.mode = 0
                                                                win.compactDetailOpen = false
                                                            }
                                                        })
                                                    }
                                                }
                                            }

                                            Label {
                                                text: qsTr("Install Locations (%1)").arg((skDetailInner.sk.locations || []).length)
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(11.5)
                                                font.weight: Font.DemiBold
                                                color: theme.foreground
                                            }

                                            Repeater {
                                                model: skDetailInner.sk.locations || []
                                                delegate: Rectangle {
                                                    required property var modelData
                                                    Layout.fillWidth: true
                                                    implicitHeight: locLblCol.implicitHeight + 10
                                                    radius: Math.min(4, theme.radius)
                                                    color: win.surfaceColor
                                                    border.color: win.subtleBorder

                                                    ColumnLayout {
                                                        id: locLblCol
                                                        anchors.fill: parent
                                                        anchors.margins: 5
                                                        spacing: 2
                                                        Label {
                                                            Layout.fillWidth: true
                                                            textFormat: Text.PlainText
                                                            font.pixelSize: win.px(10.5)
                                                            font.weight: Font.Medium
                                                            color: theme.foreground
                                                            text: modelData.is_symlink
                                                                ? qsTr("%1 (symlink)").arg(modelData.tool || "")
                                                                : (modelData.tool || "")
                                                        }
                                                        Label {
                                                            Layout.fillWidth: true
                                                            wrapMode: Text.WrapAnywhere
                                                            textFormat: Text.PlainText
                                                            font.pixelSize: win.px(10)
                                                            color: win.mutedColor
                                                            text: backend.formatDisplayPath(modelData.entry_path || "")
                                                                + (modelData.symlink_target ? (" -> " + backend.formatDisplayPath(modelData.symlink_target)) : "")
                                                        }
                                                    }
                                                }
                                            }

                                            Label {
                                                visible: (skDetailInner.sk.warnings || []).length > 0
                                                text: qsTr("Warnings")
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(11.5)
                                                font.weight: Font.DemiBold
                                                color: win.warnColor
                                            }
                                            Repeater {
                                                model: skDetailInner.sk.warnings || []
                                                delegate: Label {
                                                    required property var modelData
                                                    Layout.fillWidth: true
                                                    wrapMode: Text.Wrap
                                                    textFormat: Text.PlainText
                                                    font.pixelSize: win.px(10.5)
                                                    color: win.warnColor
                                                    text: "• " + backend.formatDisplayText(String(modelData))
                                                }
                                            }
                                        }
                                    }
                                }
                            }

                            // -------- Audit Sub-view 1: Observed Mirror Drift & Unified Diff --------
                            RowLayout {
                                spacing: 0

                                Rectangle {
                                    Layout.preferredWidth: win.compactWidth ? 260 : 340
                                    Layout.fillHeight: true
                                    color: win.surfaceColor

                                    ColumnLayout {
                                        anchors.fill: parent
                                        anchors.margins: 8
                                        spacing: 6

                                        Label {
                                            Layout.fillWidth: true
                                            textFormat: Text.PlainText
                                            elide: Text.ElideRight
                                            font.pixelSize: win.px(10.5)
                                            color: win.mutedColor
                                            text: backend.observedDiff.checked_at === undefined
                                                ? qsTr("Click Check Drift to compare live harness skills against the observed snapshot.")
                                                : (((backend.observedDiff.source_drifts || []).length > 0 || (backend.observedDiff.reappeared_slots || []).length > 0)
                                                    ? qsTr("Add: %1 · Mod: %2 · Rem: %3 · Src: %4 · Back: %5")
                                                        .arg((backend.observedDiff.added || []).length)
                                                        .arg((backend.observedDiff.modified || []).length)
                                                        .arg((backend.observedDiff.removed || []).length)
                                                        .arg((backend.observedDiff.source_drifts || []).length)
                                                        .arg((backend.observedDiff.reappeared_slots || []).length)
                                                    : qsTr("Add: %1 · Mod: %2 · Rem: %3 · Same: %4")
                                                        .arg((backend.observedDiff.added || []).length)
                                                        .arg((backend.observedDiff.modified || []).length)
                                                        .arg((backend.observedDiff.removed || []).length)
                                                        .arg(backend.observedDiff.unchanged_count || 0))
                                        }

                                        ListView {
                                            id: driftListView
                                            objectName: "driftListView"
                                            Layout.fillWidth: true
                                            Layout.fillHeight: true
                                            clip: true
                                            spacing: 3
                                            model: auditView.driftList
                                            ScrollBar.vertical: ScrollBar {}
                                            UiWheelScroll { targetFlickable: driftListView }

                                            delegate: Rectangle {
                                                required property var modelData
                                                required property int index
                                                width: driftListView.width - 4
                                                implicitHeight: drCol.implicitHeight + 10
                                                radius: Math.min(4, theme.radius)
                                                color: index === win.selectedDriftIdx ? win.selectedRowBg : "transparent"
                                                border.width: index === win.selectedDriftIdx ? 1 : 0
                                                border.color: win.subtleBorder

                                                MouseArea {
                                                    anchors.fill: parent
                                                    onClicked: {
                                                        win.selectedDriftIdx = index
                                                        win.selectedDriftFileIdx = 0
                                                    }
                                                }

                                                ColumnLayout {
                                                    id: drCol
                                                    anchors.fill: parent
                                                    anchors.margins: 5
                                                    spacing: 2

                                                    RowLayout {
                                                        Layout.fillWidth: true
                                                        spacing: 6
                                                        Label {
                                                            Layout.fillWidth: true
                                                            textFormat: Text.PlainText
                                                            elide: Text.ElideRight
                                                            font.pixelSize: win.px(11)
                                                            font.weight: Font.DemiBold
                                                            color: theme.foreground
                                                            text: modelData.slug || ""
                                                        }
                                                        Label {
                                                            textFormat: Text.PlainText
                                                            font.pixelSize: win.px(10)
                                                            color: modelData.changeKind === "removed"
                                                                ? win.dangerColor
                                                                : (modelData.changeKind === "added" ? win.okColor : win.warnColor)
                                                            text: win.driftKindLabel(modelData.changeKind || "")
                                                        }
                                                    }
                                                    Label {
                                                        visible: !!modelData.override_review_needed
                                                        textFormat: Text.PlainText
                                                        font.pixelSize: win.px(10)
                                                        font.weight: Font.DemiBold
                                                        color: win.warnColor
                                                        text: qsTr("Override review needed (%1)").arg((modelData.active_override_ids || []).length)
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }

                                Rectangle { Layout.fillHeight: true; Layout.preferredWidth: 1; color: win.borderColor; opacity: 0.35 }

                                ColumnLayout {
                                    Layout.fillWidth: true
                                    Layout.fillHeight: true
                                    spacing: 6

                                    Item { Layout.preferredHeight: 2 }

                                    RowLayout {
                                        Layout.fillWidth: true
                                        Layout.leftMargin: 10
                                        Layout.rightMargin: 10
                                        visible: auditView.selectedDriftItem !== null
                                        spacing: 6

                                        Label {
                                            Layout.fillWidth: true
                                            textFormat: Text.PlainText
                                            font.pixelSize: win.px(13)
                                            font.weight: Font.DemiBold
                                            color: theme.foreground
                                            elide: Text.ElideRight
                                            text: auditView.selectedDriftItem ? (auditView.selectedDriftItem.slug || "") : ""
                                        }
                                        UiBtn {
                                            objectName: "driftReimportBtn"
                                            compact: true
                                            accentFill: auditView.selectedDriftItem !== null && auditView.selectedDriftItem.changeKind === "source-modified"
                                            visible: auditView.selectedDriftItem !== null
                                                && backend.userEditablePacks.length > 0
                                                && (auditView.selectedDriftItem.changeKind === "source-modified"
                                                    || ((auditView.selectedDriftItem.changeKind === "modified" || auditView.selectedDriftItem.changeKind === "added")
                                                        && (auditView.selectedDriftItem.tier === "user-actionable" || auditView.selectedDriftItem.tier === "os-stock")))
                                            enabled: !backend.auditBusy && !backend.busy
                                            text: qsTr("Re-import to Pack")
                                            onClicked: win.openImportDialogForDriftItem(auditView.selectedDriftItem)
                                        }
                                        UiBtn {
                                            objectName: "driftCleanupBtn"
                                            compact: true
                                            accentFill: true
                                            visible: auditView.selectedDriftItem !== null
                                                && auditView.selectedDriftItem.changeKind === "reappeared"
                                            enabled: !backend.auditBusy && !backend.busy
                                            text: qsTr("Preview Cleanup")
                                            onClicked: {
                                                var dr = auditView.selectedDriftItem
                                                win.auditCleanupPackId = dr.pack_id || ""
                                                win.auditCleanupIncludeOsStock = (dr.tier === "os-stock")
                                                win.auditCleanupMode = dr.replacement_kind === "stub" ? "stub" : "displace"
                                                backend.clearCleanupPlan()
                                                win.auditSubTab = 2
                                                backend.runPlanCleanup(win.auditCleanupPackId, win.auditCleanupIncludeOsStock, win.auditCleanupMode)
                                            }
                                        }
                                        UiBtn {
                                            compact: true
                                            visible: auditView.selectedDriftItem !== null
                                                && (auditView.selectedDriftItem.changeKind === "modified"
                                                    || auditView.selectedDriftItem.changeKind === "removed")
                                                && backend.observedPackRegistered
                                            text: qsTr("Open Skill")
                                            onClicked: {
                                                var sl = auditView.selectedDriftItem.slug || ""
                                                win.guardDirty(function() {
                                                    if (backend.openObservedSkill(sl)) {
                                                        win.mode = 0
                                                        win.compactDetailOpen = false
                                                    }
                                                })
                                            }
                                        }
                                        Repeater {
                                            model: (auditView.selectedDriftItem && auditView.selectedDriftItem.active_override_ids) || []
                                            delegate: UiBtn {
                                                required property var modelData
                                                compact: true
                                                accentFill: true
                                                text: qsTr("Review Override: %1").arg(String(modelData))
                                                onClicked: {
                                                    var oid = String(modelData)
                                                    win.guardDirty(function() {
                                                        if (backend.openObservedOverride(oid)) {
                                                            win.mode = 1
                                                            win.compactDetailOpen = false
                                                        }
                                                    })
                                                }
                                            }
                                        }
                                    }

                                    Flow {
                                        Layout.fillWidth: true
                                        Layout.leftMargin: 10
                                        Layout.rightMargin: 10
                                        visible: auditView.selectedFileDiffs.length > 0
                                        spacing: 4

                                        Repeater {
                                            model: auditView.selectedFileDiffs
                                            delegate: UiBtn {
                                                required property var modelData
                                                required property int index
                                                compact: true
                                                accentFill: index === win.selectedDriftFileIdx
                                                subtle: index !== win.selectedDriftFileIdx
                                                text: qsTr("%1 (%2)").arg(modelData.file || "").arg(win.driftKindLabel(modelData.status || ""))
                                                onClicked: win.selectedDriftFileIdx = index
                                            }
                                        }
                                    }

                                    Flickable {
                                        id: driftDiffFlick
                                        Layout.fillWidth: true
                                        Layout.fillHeight: true
                                        Layout.leftMargin: 10
                                        Layout.rightMargin: 10
                                        Layout.bottomMargin: 10
                                        contentWidth: width
                                        contentHeight: diffHtmlEdit.implicitHeight + 12
                                        clip: true
                                        ScrollBar.vertical: ScrollBar {}
                                        UiWheelScroll { targetFlickable: driftDiffFlick }

                                        TextEdit {
                                            id: diffHtmlEdit
                                            objectName: "driftDiffViewer"
                                            width: parent.width
                                            readOnly: true
                                            selectByMouse: true
                                            wrapMode: TextEdit.Wrap
                                            textFormat: TextEdit.RichText
                                            color: theme.foreground
                                            font.family: theme.fontFamily
                                            font.pixelSize: win.px(11)
                                            text: auditView.selectedFileDiff
                                                ? backend.renderDiff(auditView.selectedFileDiff.unified_diff || "", win.markdownPalette)
                                                : (auditView.driftList.length === 0 && backend.observedDiff.checked_at !== undefined
                                                    ? "<p>" + qsTr("Live skills match the observed snapshot.") + "</p>"
                                                    : "")
                                        }
                                    }
                                }
                            }

                            // -------- Audit Sub-view 2: Reversible Cleanup & Restore --------
                            Flickable {
                                id: cleanupFlick
                                contentWidth: width
                                contentHeight: cleanCol.implicitHeight + 24
                                clip: true
                                ScrollBar.vertical: ScrollBar {}
                                UiWheelScroll { targetFlickable: cleanupFlick }

                                ColumnLayout {
                                    id: cleanCol
                                    anchors.left: parent.left
                                    anchors.right: parent.right
                                    anchors.top: parent.top
                                    anchors.margins: 12
                                    spacing: 8

                                    RowLayout {
                                        Layout.fillWidth: true
                                        spacing: 8

                                        UiCombo {
                                            id: cleanupPackCombo
                                            objectName: "cleanupPackCombo"
                                            Layout.preferredWidth: 220
                                            model: {
                                                let opts = [{ id: "", name: qsTr("All user packs") }]
                                                const ulist = backend.userEditablePacks || []
                                                for (let i = 0; i < ulist.length; ++i)
                                                    opts.push(ulist[i])
                                                return opts
                                            }
                                            textRole: "name"
                                            onActivated: function(idx) {
                                                if (idx >= 0 && idx < model.length) {
                                                    win.auditCleanupPackId = model[idx].id || ""
                                                    backend.clearCleanupPlan()
                                                }
                                            }
                                        }
                                        CheckBox {
                                            objectName: "cleanupOsStockCheck"
                                            text: qsTr("Include OS stock symlinks")
                                            checked: win.auditCleanupIncludeOsStock
                                            onToggled: {
                                                win.auditCleanupIncludeOsStock = checked
                                                backend.clearCleanupPlan()
                                            }
                                        }
                                        CheckBox {
                                            objectName: "cleanupStubModeCheck"
                                            text: qsTr("Replace with thin stubs")
                                            checked: win.auditCleanupMode === "stub"
                                            onToggled: {
                                                win.auditCleanupMode = checked ? "stub" : "displace"
                                                backend.clearCleanupPlan()
                                            }
                                        }
                                        UiBtn {
                                            objectName: "planCleanupBtn"
                                            compact: true
                                            enabled: !backend.auditBusy && !backend.busy
                                            text: qsTr("Preview Cleanup")
                                            onClicked: backend.runPlanCleanup(win.auditCleanupPackId, win.auditCleanupIncludeOsStock, win.auditCleanupMode)
                                        }
                                        UiBtn {
                                            objectName: "applyCleanupBtn"
                                            compact: true
                                            accentFill: true
                                            enabled: !backend.auditBusy && !backend.busy
                                                && win.cleanupPlanMatches
                                                && ((backend.cleanupPlan.displaceable || []).length > 0)
                                            text: qsTr("Apply Cleanup")
                                            onClicked: win.openCleanupDialogConfirm(true)
                                        }
                                        UiBtn {
                                            objectName: "restoreCleanupBtn"
                                            compact: true
                                            enabled: !backend.auditBusy && !backend.busy && backend.lastCleanupManifest !== ""
                                            text: qsTr("Restore Last Batch")
                                            onClicked: win.askAuditConfirm(
                                                "restore-cleanup",
                                                qsTr("Restore last cleanup batch?"),
                                                qsTr("This moves backed-up skill directories and symlinks back to their original locations from %1.")
                                                    .arg(backend.formatDisplayPath(backend.lastCleanupManifest))
                                            )
                                        }
                                    }

                                    Label {
                                        visible: backend.cleanupPlan.pack_id !== undefined
                                        textFormat: Text.PlainText
                                        font.pixelSize: win.px(11.5)
                                        color: theme.foreground
                                        text: qsTr("Displaceable: %1 entries · Est. savings: ~%2 frontmatter tokens (%3 total tokens) · Skipped: %4")
                                            .arg((backend.cleanupPlan.displaceable || []).length)
                                            .arg(backend.cleanupPlan.saved_frontmatter_tokens || 0)
                                            .arg(backend.cleanupPlan.saved_total_tokens || 0)
                                            .arg((backend.cleanupPlan.skipped || []).length)
                                    }

                                    Label {
                                        visible: backend.lastCleanupManifest !== ""
                                        textFormat: Text.PlainText
                                        wrapMode: Text.WrapAnywhere
                                        font.pixelSize: win.px(10.5)
                                        color: win.okColor
                                        text: qsTr("Last backup manifest: %1").arg(backend.formatDisplayPath(backend.lastCleanupManifest))
                                    }

                                    Repeater {
                                        model: backend.cleanupPlan.displaceable || []
                                        delegate: Rectangle {
                                            required property var modelData
                                            Layout.fillWidth: true
                                            implicitHeight: cDispLbl.implicitHeight + 8
                                            radius: Math.min(4, theme.radius)
                                            color: win.surfaceColor
                                            border.color: win.subtleBorder

                                            Label {
                                                id: cDispLbl
                                                anchors.fill: parent
                                                anchors.margins: 4
                                                wrapMode: Text.WrapAnywhere
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(10.5)
                                                color: theme.foreground
                                                text: qsTr("%1/%2 -> pack:%3 (%4)")
                                                    .arg(modelData.tool || "")
                                                    .arg(modelData.name || "")
                                                    .arg(modelData.imported_pack_id || "")
                                                    .arg(backend.formatDisplayPath(modelData.entry_path || ""))
                                            }
                                        }
                                    }

                                    Repeater {
                                        model: backend.cleanupPlan.skipped || []
                                        delegate: Label {
                                            required property var modelData
                                            Layout.fillWidth: true
                                            wrapMode: Text.WrapAnywhere
                                            textFormat: Text.PlainText
                                            font.pixelSize: win.px(10)
                                            color: win.mutedColor
                                            text: qsTr("Skipped %1: %2")
                                                .arg(modelData.name || "")
                                                .arg(backend.formatDisplayText(modelData.reason || ""))
                                        }
                                    }
                                }
                            }
                        }
                    }
                }

                // =========================================================
                // MODE 4: AGENT MEMORY AUDIT, READER, TOGGLES, LINT & PURGE
                // =========================================================
                Item {
                    id: memoryView
                    readonly property var memoryList: win.filteredMemories()
                    readonly property var selectedMemory: (win.selectedMemoryIdx >= 0 && win.selectedMemoryIdx < memoryList.length)
                        ? memoryList[win.selectedMemoryIdx] : null

                    ColumnLayout {
                        anchors.fill: parent
                        spacing: 0

                        // Toolbar
                        Rectangle {
                            Layout.fillWidth: true
                            Layout.preferredHeight: 44
                            color: win.surfaceColor

                            RowLayout {
                                anchors.fill: parent
                                anchors.leftMargin: 12
                                anchors.rightMargin: 12
                                spacing: 8

                                UiBtn {
                                    objectName: "scanMemoryBtn"
                                    compact: true
                                    accentFill: true
                                    enabled: !backend.auditBusy && !backend.busy
                                    text: qsTr("Scan Memories")
                                    onClicked: backend.runMemoryAudit()
                                }

                                Repeater {
                                    model: [
                                        { idx: 0, label: qsTr("Reader") },
                                        { idx: 1, label: qsTr("Toggles & Storage") },
                                        { idx: 2, label: qsTr("Purge (%1)").arg(win.stagedPurgePaths.length) }
                                    ]
                                    delegate: UiBtn {
                                        required property var modelData
                                        compact: true
                                        accentFill: win.memorySubTab === modelData.idx
                                        subtle: win.memorySubTab !== modelData.idx
                                        text: modelData.label
                                        onClicked: win.memorySubTab = modelData.idx
                                    }
                                }

                                Item { Layout.fillWidth: true }

                                Label {
                                    visible: backend.memoryReport.summary !== undefined
                                    textFormat: Text.PlainText
                                    font.pixelSize: win.px(10.5)
                                    color: win.mutedColor
                                    text: qsTr("Entries: %1 · Orphans: %2 · High lint: %3")
                                        .arg((backend.memoryReport.summary && backend.memoryReport.summary.total_entries) || 0)
                                        .arg((backend.memoryReport.summary && backend.memoryReport.summary.orphan_entries) || 0)
                                        .arg((backend.memoryReport.summary && backend.memoryReport.summary.lint_high_entries) || 0)
                                }
                            }
                        }

                        Rectangle { Layout.fillWidth: true; Layout.preferredHeight: 1; color: win.borderColor; opacity: 0.35 }

                        StackLayout {
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            currentIndex: win.memorySubTab

                            // -------- Memory Sub-view 0: Reader --------
                            RowLayout {
                                spacing: 0

                                Rectangle {
                                    Layout.preferredWidth: win.compactWidth ? 260 : 340
                                    Layout.fillHeight: true
                                    color: win.surfaceColor

                                    ColumnLayout {
                                        anchors.fill: parent
                                        anchors.margins: 8
                                        spacing: 6

                                        UiField {
                                            id: memorySearchField
                                            Layout.fillWidth: true
                                            placeholderText: qsTr("Filter memories...")
                                            text: win.memorySearch
                                            onTextChanged: {
                                                win.memorySearch = text
                                                win.selectedMemoryIdx = 0
                                            }
                                        }

                                        Flow {
                                            Layout.fillWidth: true
                                            spacing: 4
                                            Repeater {
                                                model: [
                                                    { key: "all", label: qsTr("All") },
                                                    { key: "project", label: qsTr("By Project") },
                                                    { key: "orphans", label: qsTr("Orphans") },
                                                    { key: "lint", label: qsTr("Lint") }
                                                ]
                                                delegate: UiBtn {
                                                    required property var modelData
                                                    compact: true
                                                    accentFill: win.memoryFilter === modelData.key
                                                    subtle: win.memoryFilter !== modelData.key
                                                    text: modelData.label
                                                    onClicked: {
                                                        win.memoryFilter = modelData.key
                                                        win.selectedMemoryIdx = 0
                                                    }
                                                }
                                            }
                                        }

                                        UiCombo {
                                            Layout.fillWidth: true
                                            model: {
                                                var opts = ["all"]
                                                var bag = (backend.memoryReport && backend.memoryReport.by_agent) || []
                                                for (var i = 0; i < bag.length; ++i)
                                                    opts.push(bag[i].agent)
                                                return opts
                                            }
                                            onActivated: function(idx) {
                                                if (idx >= 0 && idx < model.length) {
                                                    win.memoryAgentFilter = model[idx]
                                                    win.selectedMemoryIdx = 0
                                                }
                                            }
                                        }

                                        ListView {
                                            id: memoryListView
                                            Layout.fillWidth: true
                                            Layout.fillHeight: true
                                            clip: true
                                            spacing: 3
                                            model: memoryView.memoryList
                                            ScrollBar.vertical: ScrollBar {}
                                            UiWheelScroll { targetFlickable: memoryListView }

                                            delegate: Rectangle {
                                                required property var modelData
                                                required property int index
                                                width: ListView.view.width - 4
                                                implicitHeight: memRowCol.implicitHeight + 10
                                                radius: Math.min(4, theme.radius)
                                                color: index === win.selectedMemoryIdx ? win.selectedRowBg : "transparent"
                                                border.width: index === win.selectedMemoryIdx ? 1 : 0
                                                border.color: win.subtleBorder

                                                MouseArea {
                                                    anchors.fill: parent
                                                    onClicked: win.selectedMemoryIdx = index
                                                }

                                                ColumnLayout {
                                                    id: memRowCol
                                                    anchors.fill: parent
                                                    anchors.margins: 5
                                                    spacing: 2

                                                    RowLayout {
                                                        Layout.fillWidth: true
                                                        spacing: 6
                                                        Label {
                                                            Layout.fillWidth: true
                                                            textFormat: Text.PlainText
                                                            elide: Text.ElideRight
                                                            font.pixelSize: win.px(11)
                                                            font.weight: Font.DemiBold
                                                            color: theme.foreground
                                                            text: modelData.title || ""
                                                        }
                                                        Label {
                                                            visible: (modelData.lint_max_severity || "none") !== "none"
                                                            textFormat: Text.PlainText
                                                            font.pixelSize: win.px(9.5)
                                                            font.weight: Font.DemiBold
                                                            color: win.lintBadgeColor(modelData.lint_max_severity)
                                                            text: modelData.lint_max_severity || ""
                                                        }
                                                    }
                                                    Label {
                                                        Layout.fillWidth: true
                                                        textFormat: Text.PlainText
                                                        elide: Text.ElideRight
                                                        font.pixelSize: win.px(10)
                                                        color: win.mutedColor
                                                        text: qsTr("%1 · %2 · ~%3 tok")
                                                            .arg(modelData.agent || "")
                                                            .arg(modelData.scope || "")
                                                            .arg(modelData.est_tokens || 0)
                                                    }
                                                }
                                            }
                                        }

                                        Label {
                                            Layout.fillWidth: true
                                            visible: memoryView.memoryList.length === 0
                                            textFormat: Text.PlainText
                                            font.pixelSize: win.px(11)
                                            color: win.mutedColor
                                            text: backend.memoryReport.summary === undefined
                                                ? qsTr("Click Scan Memories to inspect agent memory stores.")
                                                : qsTr("No matching memory entries.")
                                        }
                                    }
                                }

                                Rectangle { Layout.fillHeight: true; Layout.preferredWidth: 1; color: win.borderColor; opacity: 0.35 }

                                Flickable {
                                    id: memoryDetailFlick
                                    Layout.fillWidth: true
                                    Layout.fillHeight: true
                                    contentWidth: width
                                    contentHeight: memDetailCol.implicitHeight + 20
                                    clip: true
                                    ScrollBar.vertical: ScrollBar {}
                                    UiWheelScroll { targetFlickable: memoryDetailFlick }

                                    ColumnLayout {
                                        id: memDetailCol
                                        anchors.left: parent.left
                                        anchors.right: parent.right
                                        anchors.top: parent.top
                                        anchors.margins: 12
                                        spacing: 8

                                        Label {
                                            visible: memoryView.selectedMemory === null
                                            textFormat: Text.PlainText
                                            font.pixelSize: win.px(12)
                                            color: win.mutedColor
                                            text: qsTr("Select a memory entry to read its contents, lint report, and actions.")
                                        }

                                        ColumnLayout {
                                            visible: memoryView.selectedMemory !== null
                                            Layout.fillWidth: true
                                            spacing: 8
                                            readonly property var me: memoryView.selectedMemory || ({})

                                            Label {
                                                Layout.fillWidth: true
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(15)
                                                font.weight: Font.DemiBold
                                                color: theme.foreground
                                                wrapMode: Text.Wrap
                                                text: parent.me.title || ""
                                            }

                                            Label {
                                                Layout.fillWidth: true
                                                wrapMode: Text.WrapAnywhere
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(10.5)
                                                color: win.mutedColor
                                                text: qsTr("Source: %1 (%2) · %3")
                                                    .arg(parent.me.agent || "")
                                                    .arg(parent.me.storage_kind || "")
                                                    .arg(backend.formatDisplayPath(parent.me.source_path || ""))
                                            }

                                            Label {
                                                Layout.fillWidth: true
                                                visible: !!(parent.me.project_path && parent.me.project_path !== "")
                                                wrapMode: Text.WrapAnywhere
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(10.5)
                                                color: parent.me.project_exists ? win.okColor : win.warnColor
                                                text: qsTr("Project: %1 (%2)")
                                                    .arg(backend.formatDisplayPath(parent.me.project_path || ""))
                                                    .arg(parent.me.project_exists ? qsTr("exists") : qsTr("orphaned"))
                                            }

                                            Flow {
                                                Layout.fillWidth: true
                                                spacing: 6

                                                UiBtn {
                                                    compact: true
                                                    accentFill: true
                                                    enabled: !backend.auditBusy && !backend.busy && backend.packs.length > 0
                                                    text: qsTr("Promote to Local DB")
                                                    onClicked: win.openPromoteMemoryDialog(memoryView.selectedMemory)
                                                }
                                                UiBtn {
                                                    compact: true
                                                    enabled: !backend.auditBusy && !backend.busy
                                                    text: qsTr("Copy Markdown")
                                                    onClicked: backend.exportMemoryToClipboard(memoryView.selectedMemory.id || "")
                                                }
                                                UiBtn {
                                                    compact: true
                                                    visible: !!(memoryView.selectedMemory && memoryView.selectedMemory.purgeable)
                                                    text: (memoryView.selectedMemory && win.isPurgeStaged(memoryView.selectedMemory.source_path))
                                                        ? qsTr("Unstage Purge")
                                                        : qsTr("Stage for Purge")
                                                    onClicked: win.togglePurgeStage(memoryView.selectedMemory.source_path || "")
                                                }
                                            }

                                            Repeater {
                                                model: parent.me.lint_findings || []
                                                delegate: Label {
                                                    required property var modelData
                                                    Layout.fillWidth: true
                                                    textFormat: Text.PlainText
                                                    font.pixelSize: win.px(10.5)
                                                    color: win.lintBadgeColor(modelData.severity || "low")
                                                    text: qsTr("Lint [%1]: %2 (%3 match(es))")
                                                        .arg(modelData.severity || "")
                                                        .arg(modelData.rule || "")
                                                        .arg(modelData.count || 0)
                                                }
                                            }

                                            Rectangle {
                                                Layout.fillWidth: true
                                                implicitHeight: memBodyEdit.implicitHeight + 16
                                                radius: Math.min(4, theme.radius)
                                                color: win.surfaceColor
                                                border.color: win.subtleBorder

                                                TextEdit {
                                                    id: memBodyEdit
                                                    anchors.fill: parent
                                                    anchors.margins: 8
                                                    readOnly: true
                                                    selectByMouse: true
                                                    wrapMode: TextEdit.Wrap
                                                    textFormat: TextEdit.RichText
                                                    color: theme.foreground
                                                    font.family: theme.fontFamily
                                                    font.pixelSize: win.px(11)
                                                    text: backend.renderMarkdown(memoryView.selectedMemory ? (memoryView.selectedMemory.body || "") : "", win.markdownPalette)
                                                }
                                            }
                                        }
                                    }
                                }
                            }

                            // -------- Memory Sub-view 1: Toggles & Storage --------
                            Flickable {
                                id: memoryTogglesFlick
                                contentWidth: width
                                contentHeight: toggleCol.implicitHeight + 24
                                clip: true
                                ScrollBar.vertical: ScrollBar {}
                                UiWheelScroll { targetFlickable: memoryTogglesFlick }

                                ColumnLayout {
                                    id: toggleCol
                                    anchors.left: parent.left
                                    anchors.right: parent.right
                                    anchors.top: parent.top
                                    anchors.margins: 12
                                    spacing: 8

                                    Repeater {
                                        model: (backend.memoryReport && backend.memoryReport.toggles) || []
                                        delegate: Rectangle {
                                            required property var modelData
                                            Layout.fillWidth: true
                                            implicitHeight: togInner.implicitHeight + 14
                                            radius: Math.min(4, theme.radius)
                                            color: win.surfaceColor
                                            border.color: win.subtleBorder

                                            ColumnLayout {
                                                id: togInner
                                                anchors.fill: parent
                                                anchors.margins: 7
                                                spacing: 3

                                                RowLayout {
                                                    Layout.fillWidth: true
                                                    Label {
                                                        textFormat: Text.PlainText
                                                        font.pixelSize: win.px(12)
                                                        font.weight: Font.DemiBold
                                                        color: theme.foreground
                                                        text: modelData.agent || ""
                                                    }
                                                    Item { Layout.fillWidth: true }
                                                    Label {
                                                        textFormat: Text.PlainText
                                                        font.pixelSize: win.px(10.5)
                                                        color: modelData.memory_status === "disabled" ? win.okColor : win.mutedColor
                                                        text: modelData.memory_status || "default"
                                                    }
                                                }
                                                Label {
                                                    Layout.fillWidth: true
                                                    wrapMode: Text.WrapAnywhere
                                                    textFormat: Text.PlainText
                                                    font.pixelSize: win.px(10)
                                                    color: win.mutedColor
                                                    text: backend.formatDisplayPath(modelData.config_path || "") + " · " + (modelData.config_key || "")
                                                }
                                                Label {
                                                    Layout.fillWidth: true
                                                    wrapMode: Text.Wrap
                                                    textFormat: Text.PlainText
                                                    font.pixelSize: win.px(10.5)
                                                    color: theme.foreground
                                                    text: backend.formatDisplayText(modelData.disable_hint || "")
                                                }
                                                Label {
                                                    Layout.fillWidth: true
                                                    wrapMode: Text.Wrap
                                                    textFormat: Text.PlainText
                                                    font.pixelSize: win.px(10)
                                                    color: win.mutedColor
                                                    text: backend.formatDisplayText(modelData.inventory_notes || "")
                                                }
                                            }
                                        }
                                    }
                                }
                            }

                            // -------- Memory Sub-view 2: Reversible Purge --------
                            Flickable {
                                id: memoryPurgeFlick
                                contentWidth: width
                                contentHeight: memPurgeCol.implicitHeight + 24
                                clip: true
                                ScrollBar.vertical: ScrollBar {}
                                UiWheelScroll { targetFlickable: memoryPurgeFlick }

                                ColumnLayout {
                                    id: memPurgeCol
                                    anchors.left: parent.left
                                    anchors.right: parent.right
                                    anchors.top: parent.top
                                    anchors.margins: 12
                                    spacing: 8

                                    RowLayout {
                                        Layout.fillWidth: true
                                        spacing: 8

                                        UiBtn {
                                            compact: true
                                            enabled: !backend.auditBusy && !backend.busy && win.stagedPurgePaths.length > 0
                                            text: qsTr("Preview Purge")
                                            onClicked: backend.runPlanMemoryPurge(win.stagedPurgePaths)
                                        }
                                        UiBtn {
                                            compact: true
                                            accentFill: true
                                            enabled: !backend.auditBusy && !backend.busy && win.memoryPurgePlanMatches
                                            text: qsTr("Apply Purge")
                                            onClicked: win.askAuditConfirm(
                                                "apply-memory-purge",
                                                qsTr("Apply reversible memory purge?"),
                                                qsTr("Staged Markdown memory files will be moved into the purged-memories backup directory with a restore manifest.")
                                            )
                                        }
                                        UiBtn {
                                            compact: true
                                            enabled: !backend.auditBusy && !backend.busy && backend.lastMemoryPurgeManifest !== ""
                                            text: qsTr("Restore Last Purge")
                                            onClicked: win.askAuditConfirm(
                                                "restore-memory-purge",
                                                qsTr("Restore last purged memory batch?"),
                                                qsTr("This moves backed-up Markdown memory files back to their original locations from %1.")
                                                    .arg(backend.formatDisplayPath(backend.lastMemoryPurgeManifest))
                                            )
                                        }
                                    }

                                    Label {
                                        visible: win.stagedPurgePaths.length === 0
                                        textFormat: Text.PlainText
                                        font.pixelSize: win.px(11)
                                        color: win.mutedColor
                                        text: qsTr("Stage Markdown memory files in the Reader tab to preview reversible purge.")
                                    }

                                    Repeater {
                                        model: win.stagedPurgePaths
                                        delegate: Rectangle {
                                            required property var modelData
                                            Layout.fillWidth: true
                                            implicitHeight: stLbl.implicitHeight + 8
                                            radius: Math.min(4, theme.radius)
                                            color: win.surfaceColor
                                            border.color: win.subtleBorder

                                            Label {
                                                id: stLbl
                                                anchors.fill: parent
                                                anchors.margins: 4
                                                wrapMode: Text.WrapAnywhere
                                                textFormat: Text.PlainText
                                                font.pixelSize: win.px(10.5)
                                                color: theme.foreground
                                                text: backend.formatDisplayPath(String(modelData))
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }

            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 1
                color: win.borderColor
                opacity: 0.45
            }

            // Bottom subtle status bar (fixed height so nothing shifts layout)
            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 28
                color: win.surfaceColor

                RowLayout {
                    anchors.fill: parent
                    anchors.leftMargin: 14
                    anchors.rightMargin: 14

                    Label {
                        Layout.fillWidth: true
                        textFormat: Text.PlainText
                        font.pixelSize: win.px(10)
                        color: (!(backend.busy || backend.auditBusy) && (backend.lastError !== "" || backend.auditError !== "")) ? win.dangerColor : win.mutedColor
                        elide: Text.ElideRight
                        text: (backend.busy || backend.auditBusy)
                            ? qsTr("Working: %1...").arg(backend.busy ? backend.busyAction : backend.auditBusyAction)
                            : ((backend.lastError !== "" ? backend.lastError
                                : (backend.auditError !== "" ? backend.auditError
                                    : (backend.notice !== "" ? backend.notice : qsTr("1/2/3/4/5 tabs · / search · Ctrl+N new · Ctrl+S save · Esc cancel · ? help")))))
                    }
                }
            }
        }
    }

    // Add / register another Opinionated dual-DB pack dialog
    Dialog {
        id: addPackDialog
        objectName: "addPackDialog"
        anchors.centerIn: Overlay.overlay
        modal: true
        title: qsTr("Register Opinionated AI Pack")
        Material.roundedScale: theme.radius
        background: Rectangle {
            color: theme.background
            border.color: win.subtleBorder
            radius: theme.radius
        }
        standardButtons: Dialog.Ok | Dialog.Cancel
        onOpened: {
            packIdField.text = ""
            packNameField.text = ""
            packUpField.text = ""
            packLocField.text = ""
            packCliField.text = ""
            packRepoField.text = ""
            packNameField.forceActiveFocus()
        }
        onAccepted: backend.addPack(
            packIdField.text, packNameField.text, "",
            packUpField.text, packLocField.text, packCliField.text, "", packRepoField.text
        )

        ColumnLayout {
            implicitWidth: 440
            spacing: 8
            LayoutMirroring.enabled: win.rightToLeft
            LayoutMirroring.childrenInherit: true

            UiField { id: packNameField; Layout.fillWidth: true; placeholderText: qsTr("Pack display name (e.g. Luddite Scout)") }
            UiField { id: packIdField; Layout.fillWidth: true; placeholderText: qsTr("Pack ID (optional slug)") }
            UiField { id: packUpField; Layout.fillWidth: true; placeholderText: qsTr("Path to read-only upstream.db") }
            UiField { id: packLocField; Layout.fillWidth: true; placeholderText: qsTr("Path to writable local.db") }
            UiField { id: packCliField; Layout.fillWidth: true; placeholderText: qsTr("Path to CLI script (optional)") }
            UiField { id: packRepoField; Layout.fillWidth: true; placeholderText: qsTr("Upstream GitHub owner/repo (optional)") }
        }
    }

    // Delete local entry confirmation dialog
    Dialog {
        id: deleteConfirmDialog
        objectName: "deleteConfirmDialog"
        anchors.centerIn: Overlay.overlay
        modal: true
        title: qsTr("Delete local entry?")
        Material.roundedScale: theme.radius
        background: Rectangle {
            color: theme.background
            border.color: win.subtleBorder
            radius: theme.radius
        }
        standardButtons: Dialog.Ok | Dialog.Cancel
        onAccepted: {
            var tid = win.deleteConfirmId
            var tpack = win.deleteConfirmPackId
            var tup = win.deleteConfirmUpstreamDb
            var tloc = win.deleteConfirmLocalDb
            var tident = win.deleteConfirmDbIdentity
            var tupd = win.deleteConfirmUpdatedAt
            var tdigest = win.deleteConfirmDigest
            win.deleteConfirmId = ""
            win.deleteConfirmPackId = ""
            win.deleteConfirmUpstreamDb = ""
            win.deleteConfirmLocalDb = ""
            win.deleteConfirmDbIdentity = ""
            win.deleteConfirmUpdatedAt = ""
            win.deleteConfirmDigest = ""
            if (tid !== "" && (backend.deleteLocalEntryForPackVerified(tpack, tup, tloc, tident, tupd, tdigest, tid) || backend.lastDeleteCommitted())) {
                win.localEditingNew = false
                win.localIdExplicit = false
                win.editDirty = false
                win.loadLocalEditorFromSelection()
            }
        }
        onRejected: {
            win.deleteConfirmId = ""
            win.deleteConfirmPackId = ""
            win.deleteConfirmUpstreamDb = ""
            win.deleteConfirmLocalDb = ""
            win.deleteConfirmDbIdentity = ""
            win.deleteConfirmUpdatedAt = ""
            win.deleteConfirmDigest = ""
        }

        Item {
            implicitWidth: 340
            implicitHeight: delMsgLabel.implicitHeight
            LayoutMirroring.enabled: win.rightToLeft
            LayoutMirroring.childrenInherit: true

            Label {
                id: delMsgLabel
                anchors.left: parent.left
                anchors.right: parent.right
                wrapMode: Text.Wrap
                textFormat: Text.PlainText
                color: theme.foreground
                text: qsTr("Permanently remove local:%1 from local.db? You can archive entries instead to keep them hidden.").arg(win.deleteConfirmId || win.editOriginalId)
            }
        }
    }

    // Confirmation dialog for change-driving Maintenance actions
    Dialog {
        id: maintConfirmDialog
        objectName: "maintConfirmDialog"
        anchors.centerIn: Overlay.overlay
        modal: true
        title: win.pendingMaintTitle
        Material.roundedScale: theme.radius
        background: Rectangle {
            color: theme.background
            border.color: win.subtleBorder
            radius: theme.radius
        }
        standardButtons: Dialog.Ok | Dialog.Cancel
        onAccepted: win.runConfirmedMaintAction()
        onRejected: {
            win.pendingMaintAction = ""
            win.pendingRemovePackId = ""
            focusSink.forceActiveFocus()
        }

        Item {
            implicitWidth: 380
            implicitHeight: maintConfirmLbl.implicitHeight
            LayoutMirroring.enabled: win.rightToLeft
            LayoutMirroring.childrenInherit: true

            Label {
                id: maintConfirmLbl
                anchors.left: parent.left
                anchors.right: parent.right
                wrapMode: Text.Wrap
                textFormat: Text.PlainText
                color: theme.foreground
                text: win.pendingMaintBody
            }
        }
    }

    // Unsaved local edits confirmation dialog
    Dialog {
        id: confirmDiscardDialog
        objectName: "confirmDiscardDialog"
        anchors.centerIn: Overlay.overlay
        modal: true
        title: qsTr("Unsaved local changes")
        Material.roundedScale: theme.radius
        background: Rectangle {
            color: theme.background
            border.color: win.subtleBorder
            radius: theme.radius
        }
        onRejected: {
            win.pendingDiscardAction = null
            var cancelCb = win.pendingDiscardCancel
            win.pendingDiscardCancel = null
            if (cancelCb)
                cancelCb()
        }

        ColumnLayout {
            implicitWidth: 380
            spacing: 8
            LayoutMirroring.enabled: win.rightToLeft
            LayoutMirroring.childrenInherit: true

            Label {
                id: discardMsgLbl
                Layout.fillWidth: true
                wrapMode: Text.Wrap
                textFormat: Text.PlainText
                color: theme.foreground
                text: qsTr("Save changes to the active local entry before leaving?")
            }
            Label {
                objectName: "discardErrorLbl"
                Layout.fillWidth: true
                visible: backend.lastError !== ""
                wrapMode: Text.Wrap
                textFormat: Text.PlainText
                font.pixelSize: win.px(11)
                color: win.dangerColor
                text: backend.lastError
            }
        }

        footer: Item {
            implicitHeight: discardBtnRow.implicitHeight + 20
            RowLayout {
                id: discardBtnRow
                anchors.right: parent.right
                anchors.bottom: parent.bottom
                anchors.rightMargin: 16
                anchors.bottomMargin: 12
                spacing: 8

                UiBtn {
                    objectName: "discardCancelBtn"
                    subtle: true
                    text: qsTr("Cancel")
                    onClicked: confirmDiscardDialog.reject()
                }
                UiBtn {
                    objectName: "discardDiscardBtn"
                    destructive: true
                    text: qsTr("Discard")
                    onClicked: {
                        var act = win.pendingDiscardAction
                        win.pendingDiscardAction = null
                        win.pendingDiscardCancel = null
                        win.localEditingNew = false
                        win.localIdExplicit = false
                        win.editDirty = false
                        win.loadLocalEditorFromSelection()
                        confirmDiscardDialog.close()
                        if (act)
                            act(false)
                    }
                }
                UiBtn {
                    objectName: "discardSaveBtn"
                    accentFill: true
                    enabled: win.editTitle.trim() !== "" && win.editBody.trim() !== ""
                    text: qsTr("Save")
                    onClicked: {
                        var act = win.pendingDiscardAction
                        if (win.saveCurrentLocal()) {
                            win.pendingDiscardAction = null
                            win.pendingDiscardCancel = null
                            confirmDiscardDialog.close()
                            if (act)
                                act(true)
                        }
                    }
                }
            }
        }
    }

    // Initialize new custom user pack dialog
    Dialog {
        id: newPackDialog
        objectName: "newPackDialog"
        anchors.centerIn: Overlay.overlay
        modal: true
        title: qsTr("New Custom User Pack")
        Material.roundedScale: theme.radius
        background: Rectangle {
            color: theme.background
            border.color: win.subtleBorder
            radius: theme.radius
        }
        standardButtons: Dialog.Ok | Dialog.Cancel
        onOpened: {
            newPackIdField.text = ""
            newPackNameField.text = ""
            newPackDescField.text = ""
            newPackIdField.forceActiveFocus()
        }
        onAccepted: backend.runInitUserPack(newPackIdField.text, newPackNameField.text, newPackDescField.text)

        ColumnLayout {
            implicitWidth: 400
            spacing: 8
            LayoutMirroring.enabled: win.rightToLeft
            LayoutMirroring.childrenInherit: true

            UiField { id: newPackIdField; objectName: "newPackIdField"; Layout.fillWidth: true; placeholderText: qsTr("Pack slug ID (e.g. my-python-pack)") }
            UiField { id: newPackNameField; objectName: "newPackNameField"; Layout.fillWidth: true; placeholderText: qsTr("Display name (optional)") }
            UiField { id: newPackDescField; objectName: "newPackDescField"; Layout.fillWidth: true; placeholderText: qsTr("Description (optional)") }
        }
    }

    // Import standalone / OS stock skill into a user pack (with Luddite Scout preflight)
    Dialog {
        id: importSkillDialog
        objectName: "importSkillDialog"
        anchors.centerIn: Overlay.overlay
        modal: true
        title: qsTr("Import Skill to Pack")
        Material.roundedScale: theme.radius
        background: Rectangle {
            color: theme.background
            border.color: win.subtleBorder
            radius: theme.radius
        }
        standardButtons: Dialog.Close
        onOpened: {
            importSlugField.text = ""
            importSlugField.forceActiveFocus()
        }

        readonly property string targetPackId: (importTargetPackCombo.currentIndex >= 0
            && importTargetPackCombo.currentIndex < backend.userEditablePacks.length
            && backend.userEditablePacks[importTargetPackCombo.currentIndex])
            ? (backend.userEditablePacks[importTargetPackCombo.currentIndex].id || "")
            : ""
        readonly property bool importPreviewMatches: backend.importPreview.target_slug !== undefined
            && backend.importPreview.requested_skill_path === win.importSkillPath
            && backend.importPreview.requested_pack_id === importSkillDialog.targetPackId
            && (backend.importPreview.requested_slug || "") === importSlugField.text.trim()
            && !!backend.importPreview.requested_include_os_stock === win.importIncludeOsStock
            && !!backend.importPreview.requested_allow_scout_findings === win.importAllowScoutFindings

        ColumnLayout {
            implicitWidth: 460
            spacing: 8
            LayoutMirroring.enabled: win.rightToLeft
            LayoutMirroring.childrenInherit: true

            Label {
                Layout.fillWidth: true
                textFormat: Text.PlainText
                font.weight: Font.DemiBold
                color: theme.foreground
                text: win.importSkillName + "  (" + win.tierLabel(win.importSkillTier) + ")"
            }
            Label {
                Layout.fillWidth: true
                wrapMode: Text.WrapAnywhere
                textFormat: Text.PlainText
                font.pixelSize: win.px(10.5)
                color: win.mutedColor
                text: backend.formatDisplayPath(win.importSkillPath)
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: 6

                UiCombo {
                    id: importTargetPackCombo
                    objectName: "importTargetPackCombo"
                    Layout.fillWidth: true
                    enabled: backend.userEditablePacks.length > 0
                    model: backend.userEditablePacks
                    textRole: "name"
                    onActivated: backend.clearImportPreview()
                }
                UiBtn {
                    compact: true
                    text: qsTr("+ New Pack")
                    onClicked: {
                        importSkillDialog.close()
                        newPackDialog.open()
                    }
                }
            }

            Label {
                Layout.fillWidth: true
                visible: backend.userEditablePacks.length === 0
                wrapMode: Text.Wrap
                textFormat: Text.PlainText
                font.pixelSize: win.px(10.5)
                color: win.warnColor
                text: qsTr("No custom user pack exists yet. Create one with + New Pack first.")
            }

            UiField {
                id: importSlugField
                objectName: "importSlugField"
                Layout.fillWidth: true
                placeholderText: qsTr("Target skill slug override (optional)")
                onTextEdited: backend.clearImportPreview()
            }

            CheckBox {
                visible: win.importSkillTier === "os-stock"
                checked: win.importIncludeOsStock
                text: qsTr("Allow importing OS stock symlinked skill")
                onToggled: {
                    win.importIncludeOsStock = checked
                    backend.clearImportPreview()
                }
            }

            CheckBox {
                visible: backend.auditError.indexOf("Luddite Scout blocked") >= 0
                    || !!(backend.importPreview.scout && backend.importPreview.scout.findings)
                checked: win.importAllowScoutFindings
                text: qsTr("Allow Scout findings (reviewed risk)")
                onToggled: {
                    win.importAllowScoutFindings = checked
                    backend.clearImportPreview()
                }
            }

            Label {
                Layout.fillWidth: true
                visible: backend.auditError !== ""
                wrapMode: Text.Wrap
                textFormat: Text.PlainText
                font.pixelSize: win.px(10.5)
                color: win.dangerColor
                text: backend.auditError
            }

            Rectangle {
                Layout.fillWidth: true
                visible: importSkillDialog.importPreviewMatches
                radius: Math.min(4, theme.radius)
                color: win.surfaceColor
                border.color: win.subtleBorder
                implicitHeight: impPrevLbl.implicitHeight + 10

                Label {
                    id: impPrevLbl
                    anchors.fill: parent
                    anchors.margins: 5
                    wrapMode: Text.Wrap
                    textFormat: Text.PlainText
                    font.pixelSize: win.px(10.5)
                    color: theme.foreground
                    text: importSkillDialog.importPreviewMatches
                        ? qsTr("Preview: %1 -> %2 (%3 files, %4 fm B) · Scout: %5")
                            .arg(backend.importPreview.target_slug || "")
                            .arg(backend.importPreview.pack_id || "")
                            .arg(backend.importPreview.file_count || 0)
                            .arg(backend.importPreview.frontmatter_bytes || 0)
                            .arg((backend.importPreview.scout && backend.importPreview.scout.status) || "n/a")
                        : ""
                }
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: 8
                Item { Layout.fillWidth: true }
                UiBtn {
                    objectName: "previewImportBtn"
                    enabled: !backend.auditBusy && !backend.busy && backend.userEditablePacks.length > 0
                    text: qsTr("Preview & Scout Check")
                    onClicked: {
                        backend.runImportSkill(win.importSkillPath, importSkillDialog.targetPackId, importSlugField.text, win.importIncludeOsStock, false, win.importAllowScoutFindings, false)
                    }
                }
                UiBtn {
                    objectName: "applyImportBtn"
                    accentFill: true
                    enabled: !backend.auditBusy && !backend.busy && backend.userEditablePacks.length > 0
                        && importSkillDialog.importPreviewMatches
                    text: qsTr("Apply Import")
                    onClicked: {
                        backend.runImportSkill(win.importSkillPath, importSkillDialog.targetPackId, importSlugField.text, win.importIncludeOsStock, true, win.importAllowScoutFindings, false)
                        importSkillDialog.close()
                    }
                }
            }
        }
    }

    // Promote audited agent memory entry into a registered pack's local.db
    Dialog {
        id: promoteMemoryDialog
        objectName: "promoteMemoryDialog"
        anchors.centerIn: Overlay.overlay
        modal: true
        title: qsTr("Promote Memory to Local DB")
        Material.roundedScale: theme.radius
        background: Rectangle {
            color: theme.background
            border.color: win.subtleBorder
            radius: theme.radius
        }
        standardButtons: Dialog.Cancel

        ColumnLayout {
            implicitWidth: 420
            spacing: 8
            LayoutMirroring.enabled: win.rightToLeft
            LayoutMirroring.childrenInherit: true

            Label {
                Layout.fillWidth: true
                textFormat: Text.PlainText
                font.weight: Font.DemiBold
                color: theme.foreground
                text: win.promoteMemoryTitle
            }

            UiCombo {
                id: promotePackCombo
                Layout.fillWidth: true
                model: backend.packs
                textRole: "name"
            }

            UiCombo {
                id: promoteKindCombo
                Layout.fillWidth: true
                model: ["logbook", "env", "device", "override"]
                onActivated: function(idx) {
                    if (idx >= 0 && idx < model.length)
                        win.promoteKind = model[idx]
                }
            }

            CheckBox {
                visible: win.promoteMemoryHasHighLint
                checked: win.promoteAllowSensitive
                text: qsTr("Allow high-severity lint findings")
                onToggled: win.promoteAllowSensitive = checked
            }

            UiBtn {
                accentFill: true
                Layout.alignment: Qt.AlignRight
                enabled: !backend.auditBusy && !backend.busy && backend.packs.length > 0
                text: qsTr("Promote")
                onClicked: {
                    var pid = (promotePackCombo.currentIndex >= 0 && promotePackCombo.currentIndex < backend.packs.length)
                        ? backend.packs[promotePackCombo.currentIndex].id : ""
                    if (pid)
                        backend.runPromoteMemory(win.promoteMemoryEntryId, pid, win.promoteKind, win.promoteAllowSensitive, true)
                    promoteMemoryDialog.close()
                }
            }
        }
    }

    // Confirmation dialog for Skills Audit / Observed Mirror / Cleanup actions
    Dialog {
        id: auditConfirmDialog
        objectName: "auditConfirmDialog"
        anchors.centerIn: Overlay.overlay
        modal: true
        title: win.pendingAuditConfirmTitle
        Material.roundedScale: theme.radius
        background: Rectangle {
            color: theme.background
            border.color: win.subtleBorder
            radius: theme.radius
        }
        standardButtons: Dialog.Ok | Dialog.Cancel
        onAccepted: win.runConfirmedAuditAction()
        onRejected: {
            win.pendingAuditConfirmAction = ""
            focusSink.forceActiveFocus()
        }

        Item {
            implicitWidth: 380
            implicitHeight: auditConfirmLbl.implicitHeight
            LayoutMirroring.enabled: win.rightToLeft
            LayoutMirroring.childrenInherit: true

            Label {
                id: auditConfirmLbl
                anchors.left: parent.left
                anchors.right: parent.right
                wrapMode: Text.Wrap
                textFormat: Text.PlainText
                color: theme.foreground
                text: win.pendingAuditConfirmBody
            }
        }
    }

    // Keyboard shortcuts help popup
    Popup {
        id: helpPopup
        objectName: "helpPopup"
        anchors.centerIn: Overlay.overlay
        modal: true
        focus: true
        padding: 18
        background: Rectangle {
            color: theme.background
            border.color: win.subtleBorder
            radius: theme.radius
        }

        ColumnLayout {
            implicitWidth: 390
            spacing: 6
            LayoutMirroring.enabled: win.rightToLeft
            LayoutMirroring.childrenInherit: true

            Label {
                text: qsTr("Keyboard Shortcuts")
                textFormat: Text.PlainText
                font.weight: Font.DemiBold
                font.pixelSize: win.px(14)
                color: theme.foreground
            }
            Label { text: qsTr("1 / 2 / 3 / 4 / 5  Switch Upstream, Local, Maintenance, Audit, Memory"); textFormat: Text.PlainText; color: theme.foreground }
            Label { text: qsTr("/ or Ctrl+K  Focus search"); textFormat: Text.PlainText; color: theme.foreground }
            Label { text: qsTr("Up / Down  Move through list"); textFormat: Text.PlainText; color: theme.foreground }
            Label { text: qsTr("Ctrl+N  Create new local entry"); textFormat: Text.PlainText; color: theme.foreground }
            Label { text: qsTr("Ctrl+S  Save active local entry"); textFormat: Text.PlainText; color: theme.foreground }
            Label { text: qsTr("Esc  Cancel draft or close detail"); textFormat: Text.PlainText; color: theme.foreground }
            Label { text: qsTr("? or F1  Show this help"); textFormat: Text.PlainText; color: theme.foreground }
            Label { text: qsTr("Q or Ctrl+Q  Quit"); textFormat: Text.PlainText; color: theme.foreground }
        }
    }
}
