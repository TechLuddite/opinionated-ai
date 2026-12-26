#pragma once

#include <QEventLoopLocker>
#include <QHash>
#include <QObject>
#include <QProcess>
#include <QString>
#include <QTimer>
#include <QVariantList>
#include <QVariantMap>
#include <functional>
#include <memory>

class Backend : public QObject {
    Q_OBJECT

    // Multi-pack registry state
    Q_PROPERTY(QVariantList packs READ packs NOTIFY packsChanged)
    Q_PROPERTY(QString activePackId READ activePackId NOTIFY activePackChanged)
    Q_PROPERTY(QString activePackName READ activePackName NOTIFY activePackChanged)
    Q_PROPERTY(QString activeUpstreamDb READ activeUpstreamDb NOTIFY activePackChanged)
    Q_PROPERTY(QString activeLocalDb READ activeLocalDb NOTIFY activePackChanged)
    Q_PROPERTY(QString activeLocalDbIdentity READ activeLocalDbIdentity NOTIFY localDbIdentityChanged)
    Q_PROPERTY(bool upstreamHealthy READ upstreamHealthy NOTIFY statusChanged)
    Q_PROPERTY(bool editorDirty READ editorDirty WRITE setEditorDirty NOTIFY editorDirtyChanged)
    Q_PROPERTY(bool hasProblems READ hasProblems NOTIFY activePackChanged)
    Q_PROPERTY(bool hasSkills READ hasSkills NOTIFY activePackChanged)
    Q_PROPERTY(bool hasAssets READ hasAssets NOTIFY activePackChanged)

    // Upstream read-only browser state
    Q_PROPERTY(QString upstreamSection READ upstreamSection WRITE setUpstreamSection NOTIFY upstreamFilterChanged)
    Q_PROPERTY(QString upstreamSearch READ upstreamSearch WRITE setUpstreamSearch NOTIFY upstreamFilterChanged)
    Q_PROPERTY(QString upstreamCategory READ upstreamCategory WRITE setUpstreamCategory NOTIFY upstreamFilterChanged)
    Q_PROPERTY(QString upstreamStatusFilter READ upstreamStatusFilter WRITE setUpstreamStatusFilter NOTIFY upstreamFilterChanged)
    Q_PROPERTY(QString upstreamSkillSource READ upstreamSkillSource WRITE setUpstreamSkillSource NOTIFY upstreamFilterChanged)
    Q_PROPERTY(QString upstreamSkillTier READ upstreamSkillTier WRITE setUpstreamSkillTier NOTIFY upstreamFilterChanged)
    Q_PROPERTY(QString upstreamSkillDocFilter READ upstreamSkillDocFilter WRITE setUpstreamSkillDocFilter NOTIFY upstreamFilterChanged)
    Q_PROPERTY(QVariantList upstreamCategories READ upstreamCategories NOTIFY activePackChanged)
    Q_PROPERTY(QVariantList upstreamSkillSources READ upstreamSkillSources NOTIFY activePackChanged)
    Q_PROPERTY(QVariantList upstreamSkillTiers READ upstreamSkillTiers NOTIFY activePackChanged)
    Q_PROPERTY(QVariantList upstreamItems READ upstreamItems NOTIFY upstreamListChanged)
    Q_PROPERTY(int upstreamTotalCount READ upstreamTotalCount NOTIFY upstreamListChanged)
    Q_PROPERTY(QString selectedUpstreamId READ selectedUpstreamId NOTIFY selectedUpstreamChanged)
    Q_PROPERTY(QVariantMap selectedUpstream READ selectedUpstream NOTIFY selectedUpstreamChanged)

    // Local read-write store state
    Q_PROPERTY(QString localKindFilter READ localKindFilter WRITE setLocalKindFilter NOTIFY localFilterChanged)
    Q_PROPERTY(QString localSearch READ localSearch WRITE setLocalSearch NOTIFY localFilterChanged)
    Q_PROPERTY(QVariantList localItems READ localItems NOTIFY localListChanged)
    Q_PROPERTY(QString selectedLocalId READ selectedLocalId NOTIFY selectedLocalChanged)
    Q_PROPERTY(QVariantMap selectedLocal READ selectedLocal NOTIFY selectedLocalChanged)

    // Maintenance, health, and async process state
    Q_PROPERTY(QVariantMap packStatus READ packStatus NOTIFY statusChanged)
    Q_PROPERTY(bool busy READ busy NOTIFY busyChanged)
    Q_PROPERTY(QString busyAction READ busyAction NOTIFY busyChanged)
    Q_PROPERTY(QString maintenanceLog READ maintenanceLog NOTIFY maintenanceLogChanged)
    Q_PROPERTY(QString notice READ notice NOTIFY noticeChanged)
    Q_PROPERTY(QString lastError READ lastError NOTIFY lastErrorChanged)

    // Installed-skill audit, observed mirror, import, and reversible cleanup state
    Q_PROPERTY(bool auditBusy READ auditBusy NOTIFY auditBusyChanged)
    Q_PROPERTY(QString auditBusyAction READ auditBusyAction NOTIFY auditBusyChanged)
    Q_PROPERTY(QVariantMap auditReport READ auditReport NOTIFY auditChanged)
    Q_PROPERTY(QString auditError READ auditError NOTIFY auditChanged)
    Q_PROPERTY(QVariantMap observedDiff READ observedDiff NOTIFY observedDiffChanged)
    Q_PROPERTY(QVariantMap importPreview READ importPreview NOTIFY importPreviewChanged)
    Q_PROPERTY(QVariantMap cleanupPlan READ cleanupPlan NOTIFY cleanupPlanChanged)
    Q_PROPERTY(QString lastCleanupManifest READ lastCleanupManifest NOTIFY cleanupPlanChanged)
    Q_PROPERTY(QVariantList userEditablePacks READ userEditablePacks NOTIFY packsChanged)
    Q_PROPERTY(bool observedPackRegistered READ observedPackRegistered NOTIFY packsChanged)

    // Agent memory audit, reader, toggle audit, lint, reversible purge, and promote/export state
    Q_PROPERTY(QVariantMap memoryReport READ memoryReport NOTIFY memoryChanged)
    Q_PROPERTY(QVariantMap memoryPurgePlan READ memoryPurgePlan NOTIFY memoryPurgePlanChanged)
    Q_PROPERTY(QString lastMemoryPurgeManifest READ lastMemoryPurgeManifest NOTIFY memoryPurgePlanChanged)

public:
    explicit Backend(const QString &registryPath = {}, QObject *parent = nullptr, bool autoDiscover = true,
                     const QString &initialPackId = {});
    ~Backend() override;

    QVariantList packs() const { return m_packs; }
    QString activePackId() const { return m_activePackId; }
    QString activePackName() const { return m_activePackName; }
    QString activeUpstreamDb() const { return m_activePack.upstreamDb; }
    QString activeLocalDb() const { return m_activePack.localDb; }
    QString activeLocalDbIdentity() const;
    Q_INVOKABLE QString captureLocalDbIdentityForDraft() const;
    bool upstreamHealthy() const { return m_upstreamHealthy; }
    bool editorDirty() const { return m_editorDirty; }
    void setEditorDirty(bool dirty);
    bool hasProblems() const { return m_hasProblems; }
    bool hasSkills() const { return m_hasSkills; }
    bool hasAssets() const { return m_hasAssets; }

    QString upstreamSection() const { return m_upstreamSection; }
    void setUpstreamSection(const QString &section);
    QString upstreamSearch() const { return m_upstreamSearch; }
    void setUpstreamSearch(const QString &query);
    QString upstreamCategory() const { return m_upstreamCategory; }
    void setUpstreamCategory(const QString &category);
    QString upstreamStatusFilter() const { return m_upstreamStatusFilter; }
    void setUpstreamStatusFilter(const QString &status);
    QString upstreamSkillSource() const { return m_upstreamSkillSource; }
    void setUpstreamSkillSource(const QString &source);
    QString upstreamSkillTier() const { return m_upstreamSkillTier; }
    void setUpstreamSkillTier(const QString &tier);
    QString upstreamSkillDocFilter() const { return m_upstreamSkillDocFilter; }
    void setUpstreamSkillDocFilter(const QString &docFilter);
    QVariantList upstreamCategories() const { return m_upstreamCategories; }
    QVariantList upstreamSkillSources() const { return m_upstreamSkillSources; }
    QVariantList upstreamSkillTiers() const { return m_upstreamSkillTiers; }
    QVariantList upstreamItems() const { return m_upstreamItems; }
    int upstreamTotalCount() const { return m_upstreamTotalCount; }
    QString selectedUpstreamId() const { return m_selectedUpstreamId; }
    QVariantMap selectedUpstream() const { return m_selectedUpstream; }

    QString localKindFilter() const { return m_localKindFilter; }
    void setLocalKindFilter(const QString &kind);
    QString localSearch() const { return m_localSearch; }
    void setLocalSearch(const QString &query);
    QVariantList localItems() const { return m_localItems; }
    QString selectedLocalId() const { return m_selectedLocalId; }
    QVariantMap selectedLocal() const { return m_selectedLocal; }

    QVariantMap packStatus() const { return m_packStatus; }
    bool busy() const { return m_busy; }
    QString busyAction() const { return m_busyAction; }
    QString maintenanceLog() const { return m_maintenanceLog; }
    QString notice() const { return m_notice; }
    QString lastError() const { return m_lastError; }

    // Pack management
    Q_INVOKABLE bool selectPack(const QString &packId);
    Q_INVOKABLE bool addPack(const QString &id, const QString &name, const QString &description,
                             const QString &upstreamDb, const QString &localDb, const QString &cliPath,
                             const QString &repoDir, const QString &upstreamRepo,
                             const QString &expectedRouters = {}, const QString &packRoot = {});
    Q_INVOKABLE bool removePack(const QString &packId, const QVariantMap &expectedRegistration = QVariantMap());
    Q_INVOKABLE QVariantMap packSnapshotForConfirm(const QString &packId) const;

    // Upstream selection and navigation
    Q_INVOKABLE void selectUpstream(const QString &itemId);
    Q_INVOKABLE bool openUpstreamBySlug(const QString &slug);
    Q_INVOKABLE QVariantMap draftFromUpstream(const QString &itemId, const QString &mode) const;

    // Local SQLite CRUD
    Q_INVOKABLE void selectLocal(const QString &entryId);
    Q_INVOKABLE QString saveLocalEntry(const QString &id, const QString &kind, const QString &title,
                                       const QString &summary, const QString &body, const QString &tags,
                                       const QString &supersedes, const QString &sourceSlug,
                                       const QString &relation, bool isNew = true, bool autoDedupeId = false,
                                       const QString &sourceType = {});
    Q_INVOKABLE QString saveLocalEntryForPack(const QString &packId, const QString &expectedUpstreamDb,
                                              const QString &expectedLocalDb,
                                              const QString &id, const QString &kind, const QString &title,
                                              const QString &summary, const QString &body, const QString &tags,
                                              const QString &supersedes, const QString &sourceSlug,
                                              const QString &relation, bool isNew = true, bool autoDedupeId = false,
                                              const QString &sourceType = {},
                                              const QString &expectedDbIdentity = {},
                                              const QString &expectedUpdatedAt = {},
                                              const QString &expectedDigest = {},
                                              bool requireRevisionTokens = true);
    Q_INVOKABLE bool flushPendingPackReload();
    Q_INVOKABLE bool setLocalActive(const QString &entryId, bool active);
    Q_INVOKABLE bool setLocalActiveForPack(const QString &packId, const QString &expectedUpstreamDb,
                                           const QString &expectedLocalDb, const QString &expectedDbIdentity,
                                           const QString &entryId, bool active,
                                           const QString &expectedUpdatedAt = {},
                                           const QString &expectedDigest = {});
    Q_INVOKABLE bool deleteLocalEntry(const QString &entryId);
    Q_INVOKABLE bool deleteLocalEntryForPack(const QString &packId, const QString &expectedUpstreamDb,
                                             const QString &expectedLocalDb, const QString &entryId);
    Q_INVOKABLE bool deleteLocalEntryForPackVerified(const QString &packId, const QString &expectedUpstreamDb,
                                                     const QString &expectedLocalDb, const QString &expectedDbIdentity,
                                                     const QString &expectedUpdatedAt, const QString &expectedDigest,
                                                     const QString &entryId);

    // Maintenance and async commands
    Q_INVOKABLE QVariantMap lastSavedLocalRevision() const { return m_lastSavedLocalRevision; }
    Q_INVOKABLE QString lastCreatedLocalDbIdentity() const { return m_lastCreatedLocalDbIdentity; }
    Q_INVOKABLE bool lastDeleteCommitted() const { return m_lastDeleteCommitted; }
    Q_INVOKABLE void refreshAll();
    Q_INVOKABLE void runVerifyHash();
    Q_INVOKABLE void runDiscoverSave();
    Q_INVOKABLE void runCheckUpdates();
    Q_INVOKABLE void runApplyUpdate(bool pullFirst);
    Q_INVOKABLE void runReinstallRouters();
    Q_INVOKABLE void clearLog();
    Q_INVOKABLE void copyToClipboard(const QString &text);
    Q_INVOKABLE QString renderMarkdown(const QString &source, const QVariantMap &palette) const;
    Q_INVOKABLE QString renderAssetBody(const QString &body, const QString &pathOrTitle, const QVariantMap &palette) const;
    Q_INVOKABLE QString renderDiff(const QString &diffText, const QVariantMap &palette) const;

    // Installed-skill audit, observed mirror, import, and reversible cleanup
    bool auditBusy() const { return m_auditBusy; }
    QString auditBusyAction() const { return m_auditBusyAction; }
    QVariantMap auditReport() const { return m_auditReport; }
    QString auditError() const { return m_auditError; }
    QVariantMap observedDiff() const { return m_observedDiff; }
    QVariantMap importPreview() const { return m_importPreview; }
    QVariantMap cleanupPlan() const { return m_cleanupPlan; }
    QString lastCleanupManifest() const { return m_lastCleanupManifest; }
    QVariantList userEditablePacks() const;
    bool observedPackRegistered() const;

    Q_INVOKABLE void runSkillAudit();
    Q_INVOKABLE void runSyncObserved();
    Q_INVOKABLE void runDiffObserved();
    Q_INVOKABLE void runInitUserPack(const QString &packId, const QString &name = {}, const QString &description = {});
    Q_INVOKABLE void runImportSkill(const QString &skillPath, const QString &packId, const QString &slug = {},
                                        bool includeOsStock = false, bool apply = false,
                                        bool allowScoutFindings = false, bool skipScout = false);
    Q_INVOKABLE void clearImportPreview();
    Q_INVOKABLE void runPlanCleanup(const QString &packId = {}, bool includeOsStock = false,
                                    const QString &mode = QStringLiteral("displace"));
    Q_INVOKABLE void runApplyCleanup(const QString &packId = {}, bool includeOsStock = false,
                                     const QString &mode = QStringLiteral("displace"));
    Q_INVOKABLE void runRestoreCleanup(const QString &manifestPath, bool force = false);
    Q_INVOKABLE void clearCleanupPlan();
    Q_INVOKABLE QString formatDisplayPath(const QString &path) const;
    Q_INVOKABLE QString formatDisplayText(const QString &text) const;
    Q_INVOKABLE bool openObservedSkill(const QString &slugOrCanonicalKey = {});
    Q_INVOKABLE bool openObservedOverride(const QString &overrideId);

    // Agent memory audit, reader, reversible purge, and promote/export
    QVariantMap memoryReport() const { return m_memoryReport; }
    QVariantMap memoryPurgePlan() const { return m_memoryPurgePlan; }
    QString lastMemoryPurgeManifest() const { return m_lastMemoryPurgeManifest; }

    Q_INVOKABLE void runMemoryAudit();
    Q_INVOKABLE void runPlanMemoryPurge(const QStringList &paths);
    Q_INVOKABLE void runApplyMemoryPurge(const QStringList &paths);
    Q_INVOKABLE void runRestoreMemoryPurge(const QString &manifestPath, bool force = false);
    Q_INVOKABLE void clearMemoryPurgePlan();
    Q_INVOKABLE void runPromoteMemory(const QString &entryId, const QString &packId,
                                        const QString &kind = QStringLiteral("logbook"),
                                        bool allowSensitive = false, bool apply = true);
    Q_INVOKABLE void exportMemoryToClipboard(const QString &entryId);

signals:
    void packsChanged();
    void activePackChanged();
    void upstreamFilterChanged();
    void upstreamListChanged();
    void selectedUpstreamChanged();
    void localFilterChanged();
    void localListChanged();
    void selectedLocalChanged();
    void statusChanged();
    void busyChanged();
    void auditBusyChanged();
    void auditChanged();
    void observedDiffChanged();
    void importPreviewChanged();
    void cleanupPlanChanged();
    void memoryChanged();
    void memoryPurgePlanChanged();
    void maintenanceLogChanged();
    void noticeChanged();
    void lastErrorChanged();
    void editorDirtyChanged();
    void localDbIdentityChanged();

private:
    friend class OpinionatedTests;
    struct PackRecord {
        QString id;
        QString name;
        QString description;
        QString upstreamDb;
        QString localDb;
        QString cliPath;
        QString packRoot;
        QString repoDir;
        QString upstreamRepo;
        QString expectedRouters;
        bool packRootExplicit = false;
    };

    static bool packRegistrationsEqual(const PackRecord &a, const PackRecord &b);
    static void setFailProcFdCountdownForTest(int count);
    static void setForceGitTopDirTimeoutForTest(bool force);
    static void setBeforeLocalLockAcquireHookForTest(std::function<void()> hook);
    static void setBeforeLocalSaveLockHookForTest(std::function<void()> hook);
    static void setBeforeMaintenanceLockAcquireHookForTest(std::function<void()> hook);
    static void setBeforeMaintenanceLaunchHookForTest(std::function<void()> hook);
    static void setAfterMaintenanceProcStartHookForTest(std::function<void()> hook);
    static void setBeforeRemovePackLockAcquireHookForTest(std::function<void()> hook);
    bool initRegistry();
    bool revalidateRegistryConnLocked(QString *errOut = nullptr) const;
    bool verifyLiveCrossPackOwnershipLocked(const QString &packId, const QString &upstreamDb,
                                            const QString &localDb, QString *errOut = nullptr) const;
    bool reopenUpstreamIfChanged();
    void populateUpstreamSections();
    QString preferredUpstreamSection() const;
    void syncUpstreamFiltersAndNotify(bool prevHasProblems, bool prevHasSkills, bool prevHasAssets,
                                      const QVariantList &prevCategories, bool forceNotify);
    bool verifyActiveUpstreamReady(QHash<QString, QString> *metaOut = nullptr, QString *errOut = nullptr,
                                   const QString &requiredSourceSlug = {}, bool *sourceMissingOnlyOut = nullptr,
                                   const QString &requiredSourceType = {}) const;
    void seedDefaultPackIfEmpty();
    bool addPackImpl(const QString &id, const QString &name, const QString &description,
                     const QString &upstreamDb, const QString &localDb, const QString &cliPath,
                     const QString &repoDir, const QString &upstreamRepo,
                     const QString &expectedRouters, const QString &packRoot,
                     bool activateAfterSave);
    void loadPacksFromRegistry();
    QString activeUpstreamGeneration() const;
    void openActivePackDatabases();
    void closeActivePackDatabases();
    void clearActivePackState();
    bool verifyExpectedLocalDbIdentityBeforeOpen(const QString &expectedDbIdentity, const QString &actionLabel,
                                                 QString *errOut) const;
    bool ensureLocalSchema(bool refuseIfExists = false, const QString &expectedDbIdentity = {});
    bool setLocalActiveImpl(const QString &packId, const QString &expectedUpstreamDb,
                            const QString &expectedLocalDb, const QString &expectedDbIdentity,
                            const QString &entryId, bool active,
                            const QString &expectedUpdatedAt, const QString &expectedDigest,
                            bool requireConfirmedIdentity);
    bool deleteLocalEntryImpl(const QString &packId, const QString &expectedUpstreamDb,
                              const QString &expectedLocalDb, const QString &expectedDbIdentity,
                              const QString &expectedUpdatedAt, const QString &expectedDigest,
                              const QString &entryId, bool requireConfirmedIdentity);
    void loadUpstreamCategories();
    void loadUpstreamSkillSources();
    void loadUpstreamSkillTiers();
    void reloadUpstreamList();
    void loadSelectedUpstreamDetail();
    void reloadLocalList();
    void loadSelectedLocalDetail();
    void computeStatus(const QVariantMap &remoteUpdateOverride = {});
    QVariantList linkedLocalEntriesFor(const QString &slug) const;
    QHash<QString, QString> readActiveUpstreamMeta() const;
    QString computeFileSha256(const QString &path) const;
    bool quickCheckDb(const QString &path) const;
    QString buildFtsExpr(const QString &raw, bool requireAll) const;
    QString slugify(const QString &text) const;
    QString utcNow() const;
    void appendLog(const QString &line);
    void setNotice(const QString &msg);
    void setLastError(const QString &err);
    void applyPostProcessRegistryReload(const PackRecord &finishedPackRecord, const QString &finishedUpGen,
                                        bool reloadUp, bool reloadLoc,
                                        bool checkOnly, const QVariantMap &upd, const QString &updState,
                                        const QString &verifiedRepoDir = {});
    void reconcileActivePackAfterRegistryReload(const QString &removedPackId = {});
    bool revalidateActivePackRegistrationForMaintenance(const std::function<void()> &onValidated, QString *errOut = nullptr);
    void invalidateUpdateCacheForPackAndCheckout(const QString &packId, const QString &repoDir);
    void startProcess(const QString &action, const QString &program, const QStringList &args,
                      bool parseStatusJson = false, bool reloadUpstreamAfter = false,
                      bool reloadLocalAfter = false, bool isVerifiedInstaller = false);

    enum class AuditOp {
        None,
        Audit,
        SyncObserved,
        DiffObserved,
        InitPack,
        ImportPreview,
        ImportApply,
        PlanCleanup,
        ApplyCleanup,
        RestoreCleanup,
        MemoryAudit,
        MemoryPurgePlan,
        MemoryPurgeApply,
        MemoryPurgeRestore,
        MemoryPromote,
        MemoryExport,
    };

    QString resolveSkillpackScriptPath(const QString &fileName, const char *envVar, QString *errOut = nullptr) const;
    QString resolveAuditScriptPath(QString *errOut = nullptr) const;
    void setAuditError(const QString &err);
    void startAuditProcess(AuditOp op, const QString &action, const QStringList &subArgs,
                           bool passRegistry = true, const QString &targetPackId = {},
                           const QString &targetManifest = {},
                           const QVariantMap &pendingPreviewParams = {},
                           const QString &scriptName = QStringLiteral("audit.py"),
                           const char *scriptEnvVar = "OPINIONATED_AUDIT_SCRIPT");
    void handleAuditProcessFinished(AuditOp op, const QString &action, int code, QProcess::ExitStatus status,
                                    const QByteArray &stdoutData, bool stdoutTruncated,
                                    const QByteArray &stderrData, const QString &targetPackId,
                                    const QString &targetManifest, const QVariantMap &previewParams = {});
    QString resolveObservedSlugForKey(const QString &slugOrCanonicalKey) const;

    QString m_registryPath;
    bool m_autoDiscover = true;
    QString m_regConnName;
    QString m_upConnName;
    QString m_locConnName;

    QList<PackRecord> m_packRecords;
    QVariantList m_packs;
    QString m_activePackId;
    QString m_activePackName;
    PackRecord m_activePack;
    bool m_editorDirty = false;
    bool m_pendingActivePackReload = false;

    bool m_hasProblems = false;
    bool m_hasSkills = false;
    bool m_hasAssets = false;
    bool m_hasNonEmptyAssets = false;
    bool m_upstreamOpen = false;
    bool m_upstreamHealthy = false;
    bool m_localOpen = false;
    QPair<quint64, quint64> m_regConnDevIno{0, 0};
    QHash<QString, QPair<quint64, quint64>> m_regSidecarDevInos;
    QPair<quint64, quint64> m_upConnDevIno{0, 0};
    qint64 m_upConnSize = -1;
    QPair<qint64, qint64> m_upConnMtime{0, 0};
    QPair<quint64, quint64> m_localConnDevIno{0, 0};

    QString m_upstreamSection = QStringLiteral("skills");
    QString m_upstreamSearch;
    QString m_upstreamCategory;
    QString m_upstreamStatusFilter;
    QString m_upstreamSkillSource;
    QString m_upstreamSkillTier;
    QString m_upstreamSkillDocFilter;
    QVariantList m_upstreamCategories;
    QVariantList m_upstreamSkillSources;
    QVariantList m_upstreamSkillTiers;
    QHash<QString, QString> m_upstreamSkillTierBySlug;
    QVariantList m_upstreamItems;
    int m_upstreamTotalCount = 0;
    QString m_selectedUpstreamId;
    QVariantMap m_selectedUpstream;

    QString m_localKindFilter = QStringLiteral("all");
    QString m_localSearch;
    QVariantList m_localItems;
    QString m_selectedLocalId;
    QVariantMap m_selectedLocal;
    QVariantMap m_lastSavedLocalRevision;
    QString m_lastCreatedLocalDbIdentity;
    bool m_lastDeleteCommitted = false;

    QVariantMap m_packStatus;
    QHash<QString, QVariantMap> m_cachedUpdateByPack;
    QHash<QString, QString> m_cachedUpstreamGenByPack;
    QHash<QString, QString> m_cachedUpdateRepoDirByPack;
    bool m_busy = false;
    QString m_busyAction;
    QString m_maintenanceLog;
    QString m_notice;
    QString m_lastError;

    QProcess m_proc;
    QTimer m_procTimeout;
    QByteArray m_procStdout;
    bool m_procStdoutTruncated = false;
    QString m_procPackId;
    QString m_procUpstreamDb;
    QString m_procLocalDb;
    PackRecord m_procPackRecord;
    QString m_procUpstreamGen;
    bool m_procParseStatusJson = false;
    bool m_procReloadUpstream = false;
    bool m_procReloadLocal = false;
    std::unique_ptr<QEventLoopLocker> m_procLocker;

    bool m_auditBusy = false;
    QString m_auditBusyAction;
    AuditOp m_auditOp = AuditOp::None;
    QString m_auditTargetPackId;
    QString m_auditTargetManifest;
    QProcess m_auditProc;
    QTimer m_auditTimeout;
    QTimer m_auditKillTimer;
    QByteArray m_auditStdout;
    bool m_auditStdoutTruncated = false;
    QByteArray m_auditStderr;
    std::unique_ptr<QEventLoopLocker> m_auditLocker;
    QVariantMap m_pendingImportPreviewParams;
    QVariantMap m_auditReport;
    QString m_auditError;
    QVariantMap m_observedDiff;
    QVariantMap m_importPreview;
    QVariantMap m_cleanupPlan;
    QString m_lastCleanupManifest;
    QVariantMap m_memoryReport;
    QVariantMap m_memoryPurgePlan;
    QString m_lastMemoryPurgeManifest;
};
