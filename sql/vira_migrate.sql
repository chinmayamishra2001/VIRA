/* =====================================================================================
   VIRA: migration (SQL Server)
   Brings a VIRA database up to date with the current code. Generated 04 Dec 2026.

   1. Creates the tables that don't exist yet: AccessGrants, AccessRequests, AccessRequestFiles, AccessRequestEvents, AppFeedback, AppFeedbackEmails
      (and any other VIRA table that's missing).
   2. Adds the columns that newer versions of VIRA use to tables that already exist
      (e.g. AccessModules.NeedsApproval). Existing data is kept; nothing is dropped.

   Safe to run more than once. Run it on the database VIRA uses (USE <your database>; first).
   ===================================================================================== */
SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
SET XACT_ABORT ON;
GO

/* ------------------------------------------------------------------------------------- 
   1. Missing tables
   ------------------------------------------------------------------------------------- */
IF OBJECT_ID(N'dbo.AccessGrants', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[AccessGrants] (
        [GrantId]         INT IDENTITY(1,1) NOT NULL,
        [ModuleKey]       NVARCHAR(60) NOT NULL,
        [PrincipalType]   NVARCHAR(12) NOT NULL,
        [PrincipalKey]    NVARCHAR(200) NOT NULL,
        [DisplayName]     NVARCHAR(300) NULL,
        [Detail]          NVARCHAR(300) NULL,
        [ExpiresAt]       DATETIME NULL,
        [ExpiryLogged]    BIT NOT NULL CONSTRAINT [DF_AccessGrants_ExpiryLogged] DEFAULT ((0)),
        [RequestId]       INT NULL,
        [Note]            NVARCHAR(400) NULL,
        [CreatedBy]       NVARCHAR(200) NULL,
        [CreatedDate]     DATETIME NOT NULL CONSTRAINT [DF_AccessGrants_Created] DEFAULT (getdate()),
        PRIMARY KEY CLUSTERED ([GrantId])
    );
    CREATE NONCLUSTERED INDEX [IX_AccessGrants_Principal] ON dbo.[AccessGrants] ([PrincipalType], [PrincipalKey]);
END
GO
IF OBJECT_ID(N'dbo.AccessRequests', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[AccessRequests] (
        [RequestId]        INT IDENTITY(1,1) NOT NULL,
        [UserObjectId]     NVARCHAR(100) NOT NULL,
        [UserName]         NVARCHAR(200) NULL,
        [UserEmail]        NVARCHAR(200) NULL,
        [Department]       NVARCHAR(200) NULL,
        [ModuleKey]        NVARCHAR(60) NOT NULL,
        [Reason]           NVARCHAR(1000) NULL,
        [RequestedUntil]   DATETIME NULL,
        [Status]           NVARCHAR(12) NOT NULL,
        [DecidedBy]        NVARCHAR(200) NULL,
        [DecidedDate]      DATETIME NULL,
        [DecisionNote]     NVARCHAR(400) NULL,
        [GrantedUntil]     DATETIME NULL,
        [CreatedDate]      DATETIME NOT NULL CONSTRAINT [DF_AccessRequests_Created] DEFAULT (getdate()),
        [EmailedAt]        DATETIME NULL,
        [EmailStatus]      NVARCHAR(300) NULL,
        [Round]            INT NOT NULL CONSTRAINT [DF_AccessRequests_Round] DEFAULT ((1)),
        [ManagerOid]       NVARCHAR(64) NULL,
        [ManagerEmail]     NVARCHAR(320) NULL,
        [ManagerName]      NVARCHAR(300) NULL,
        PRIMARY KEY CLUSTERED ([RequestId])
    );
    CREATE NONCLUSTERED INDEX [IX_AccessRequests_Status] ON dbo.[AccessRequests] ([Status], [CreatedDate] DESC);
    CREATE NONCLUSTERED INDEX [IX_AccessRequests_User] ON dbo.[AccessRequests] ([UserObjectId], [CreatedDate] DESC);
END
GO
IF OBJECT_ID(N'dbo.AccessRequestFiles', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[AccessRequestFiles] (
        [FileId]        INT IDENTITY(1,1) NOT NULL,
        [RequestId]     INT NOT NULL,
        [Round]         INT NOT NULL,
        [FileName]      NVARCHAR(200) NOT NULL,
        [ContentType]   NVARCHAR(60) NOT NULL,
        [SizeBytes]     INT NOT NULL,
        [Data]          VARBINARY(MAX) NOT NULL,
        [UploadedBy]    NVARCHAR(200) NULL,
        [CreatedDate]   DATETIME NOT NULL CONSTRAINT [DF_AccessRequestFiles_Created] DEFAULT (getdate()),
        PRIMARY KEY CLUSTERED ([FileId])
    );
    CREATE NONCLUSTERED INDEX [IX_AccessRequestFiles_Request] ON dbo.[AccessRequestFiles] ([RequestId]);
END
GO
IF OBJECT_ID(N'dbo.AccessRequestEvents', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[AccessRequestEvents] (
        [EventId]     INT IDENTITY(1,1) NOT NULL,
        [RequestId]   INT NOT NULL,
        [At]          DATETIME NOT NULL CONSTRAINT [DF_AccessRequestEvents_At] DEFAULT (getdate()),
        [Kind]        NVARCHAR(20) NOT NULL,
        [Actor]       NVARCHAR(200) NULL,
        [ActorName]   NVARCHAR(200) NULL,
        [Note]        NVARCHAR(1000) NULL,
        PRIMARY KEY CLUSTERED ([EventId])
    );
    CREATE NONCLUSTERED INDEX [IX_AccessRequestEvents_Request] ON dbo.[AccessRequestEvents] ([RequestId], [EventId]);
END
GO
IF OBJECT_ID(N'dbo.AppFeedback', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[AppFeedback] (
        [FeedbackId]       INT IDENTITY(1,1) NOT NULL,
        [CreatedDate]      DATETIME NOT NULL CONSTRAINT [DF_AppFeedback_Created] DEFAULT (getdate()),
        [UserObjectId]     NVARCHAR(100) NOT NULL,
        [UserName]         NVARCHAR(200) NULL,
        [UserEmail]        NVARCHAR(200) NULL,
        [Rating]           TINYINT NOT NULL,
        [Kind]             NVARCHAR(12) NOT NULL,
        [Area]             NVARCHAR(30) NOT NULL,
        [Tags]             NVARCHAR(500) NULL,
        [Comment]          NVARCHAR(2000) NULL,
        [Recommendation]   NVARCHAR(2000) NULL,
        [Status]           NVARCHAR(12) NOT NULL CONSTRAINT [DF_AppFeedback_Status] DEFAULT ('new'),
        [Reply]            NVARCHAR(1500) NULL,
        [RepliedBy]        NVARCHAR(200) NULL,
        [RepliedDate]      DATETIME NULL,
        [UpdatedBy]        NVARCHAR(200) NULL,
        [UpdatedDate]      DATETIME NULL,
        PRIMARY KEY CLUSTERED ([FeedbackId])
    );
    CREATE NONCLUSTERED INDEX [IX_AppFeedback_Created] ON dbo.[AppFeedback] ([CreatedDate] DESC);
    CREATE NONCLUSTERED INDEX [IX_AppFeedback_User] ON dbo.[AppFeedback] ([UserObjectId], [CreatedDate] DESC);
END
GO
IF OBJECT_ID(N'dbo.AppFeedbackEmails', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[AppFeedbackEmails] (
        [EmailId]      INT IDENTITY(1,1) NOT NULL,
        [FeedbackId]   INT NOT NULL,
        [At]           DATETIME NOT NULL CONSTRAINT [DF_AppFeedbackEmails_At] DEFAULT (getdate()),
        [Kind]         NVARCHAR(12) NOT NULL,
        [ToEmail]      NVARCHAR(200) NULL,
        [FromEmail]    NVARCHAR(200) NULL,
        [Subject]      NVARCHAR(300) NULL,
        [Result]       NVARCHAR(300) NOT NULL,
        [Actor]        NVARCHAR(200) NULL,
        PRIMARY KEY CLUSTERED ([EmailId])
    );
    CREATE NONCLUSTERED INDEX [IX_AppFeedbackEmails_Feedback] ON dbo.[AppFeedbackEmails] ([FeedbackId], [EmailId]);
END
GO
IF OBJECT_ID(N'dbo.BotState', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[BotState] (
        [Id]          NVARCHAR(450) NOT NULL,
        [State]       NVARCHAR(MAX) NOT NULL,
        [UpdatedAt]   DATETIME2 NULL DEFAULT (getdate()),
        PRIMARY KEY CLUSTERED ([Id])
    );
END
GO
IF OBJECT_ID(N'dbo.ActiveSessions', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[ActiveSessions] (
        [Email]         NVARCHAR(256) NOT NULL,
        [SessionData]   NVARCHAR(MAX) NOT NULL,
        [UpdatedAt]     DATETIME2 NULL DEFAULT (getdate()),
        PRIMARY KEY CLUSTERED ([Email])
    );
END
GO
IF OBJECT_ID(N'dbo.ChatLogs', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[ChatLogs] (
        [Id]               INT IDENTITY(1,1) NOT NULL,
        [Email]            NVARCHAR(256) NOT NULL,
        [UserMessage]      NVARCHAR(MAX) NULL,
        [ViraResponse]     NVARCHAR(MAX) NULL,
        [Timestamp]        DATETIME2 NULL DEFAULT (getdate()),
        [Classification]   NVARCHAR(256) NULL,
        PRIMARY KEY CLUSTERED ([Id])
    );
END
GO
IF OBJECT_ID(N'dbo.UserFeedback', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[UserFeedback] (
        [Id]                    INT IDENTITY(1,1) NOT NULL,
        [Email]                 NVARCHAR(256) NOT NULL,
        [Rating]                NVARCHAR(50) NOT NULL,
        [Comments]              NVARCHAR(MAX) NULL,
        [ConversationId]        NVARCHAR(256) NULL,
        [ConversationHistory]   NVARCHAR(MAX) NULL,
        [IsEdited]              BIT NULL DEFAULT ((0)),
        [EditedAt]              DATETIME2 NULL,
        [Timestamp]             DATETIME2 NULL DEFAULT (getdate()),
        PRIMARY KEY CLUSTERED ([Id])
    );
END
GO
IF OBJECT_ID(N'dbo.BotLogs', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[BotLogs] (
        [LogId]            INT IDENTITY(1,1) NOT NULL,
        [Timestamp]        DATETIME2 NULL DEFAULT (getdate()),
        [Level]            NVARCHAR(50) NULL,
        [Logger]           NVARCHAR(100) NULL,
        [Message]          NVARCHAR(MAX) NULL,
        [Exception]        NVARCHAR(MAX) NULL,
        [ApiEndpoint]      NVARCHAR(250) NULL,
        [ResponseTimeMS]   INT NULL,
        [Status]           NVARCHAR(50) NULL,
        PRIMARY KEY CLUSTERED ([LogId])
    );
END
GO
IF OBJECT_ID(N'dbo.WebUserPreferences', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[WebUserPreferences] (
        [UserObjectId]   NVARCHAR(100) NOT NULL,
        [Favorites]      NVARCHAR(MAX) NULL,
        [UpdatedDate]    DATETIME NOT NULL CONSTRAINT [DF_WebUserPreferences_Updated] DEFAULT (getdate()),
        [Language]       NVARCHAR(10) NULL,
        [MenuLayout]     NVARCHAR(12) NULL,
        [AccentColor]    NVARCHAR(9) NULL,
        [Theme]          NVARCHAR(8) NULL,
        PRIMARY KEY CLUSTERED ([UserObjectId])
    );
END
GO
IF OBJECT_ID(N'dbo.WebChatMessages', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[WebChatMessages] (
        [Id]               BIGINT IDENTITY(1,1) NOT NULL,
        [ConversationId]   NVARCHAR(200) NOT NULL,
        [UserObjectId]     NVARCHAR(100) NOT NULL,
        [ActivityId]       NVARCHAR(100) NOT NULL,
        [FromUser]         BIT NOT NULL,
        [ActivityJson]     NVARCHAR(MAX) NOT NULL,
        [CreatedDate]      DATETIME NOT NULL CONSTRAINT [DF_WebChatMessages_Created] DEFAULT (getdate()),
        [UpdatedDate]      DATETIME NULL,
        PRIMARY KEY CLUSTERED ([Id])
    );
    CREATE NONCLUSTERED INDEX [IX_WebChatMessages_Activity] ON dbo.[WebChatMessages] ([ConversationId], [ActivityId]);
    CREATE NONCLUSTERED INDEX [IX_WebChatMessages_User] ON dbo.[WebChatMessages] ([UserObjectId], [ConversationId], [Id]);
END
GO
IF OBJECT_ID(N'dbo.AccessRoles', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[AccessRoles] (
        [RoleId]        INT IDENTITY(1,1) NOT NULL,
        [Name]          NVARCHAR(100) NOT NULL,
        [Description]   NVARCHAR(400) NULL,
        [CreatedBy]     NVARCHAR(200) NULL,
        [CreatedDate]   DATETIME NOT NULL CONSTRAINT [DF_AccessRoles_Created] DEFAULT (getdate()),
        PRIMARY KEY CLUSTERED ([RoleId]),
        CONSTRAINT [UQ_AccessRoles_Name] UNIQUE NONCLUSTERED ([Name])
    );
END
GO
IF OBJECT_ID(N'dbo.AccessRolePermissions', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[AccessRolePermissions] (
        [RoleId]       INT NOT NULL,
        [Permission]   NVARCHAR(60) NOT NULL,
        CONSTRAINT [PK_AccessRolePermissions] PRIMARY KEY CLUSTERED ([RoleId], [Permission])
    );
END
GO
IF OBJECT_ID(N'dbo.AccessAssignments', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[AccessAssignments] (
        [AssignmentId]    INT IDENTITY(1,1) NOT NULL,
        [RoleId]          INT NOT NULL,
        [PrincipalType]   NVARCHAR(12) NOT NULL,
        [PrincipalKey]    NVARCHAR(200) NOT NULL,
        [DisplayName]     NVARCHAR(300) NULL,
        [Detail]          NVARCHAR(300) NULL,
        [CreatedBy]       NVARCHAR(200) NULL,
        [CreatedDate]     DATETIME NOT NULL CONSTRAINT [DF_AccessAssignments_Created] DEFAULT (getdate()),
        [ExpiresAt]       DATETIME NULL,
        [ExpiryLogged]    BIT NOT NULL CONSTRAINT [DF_AccessAssignments_ExpiryLogged] DEFAULT ((0)),
        [Note]            NVARCHAR(400) NULL,
        PRIMARY KEY CLUSTERED ([AssignmentId]),
        CONSTRAINT [UQ_AccessAssignments] UNIQUE NONCLUSTERED ([RoleId], [PrincipalType], [PrincipalKey])
    );
    CREATE NONCLUSTERED INDEX [IX_AccessAssignments_Principal] ON dbo.[AccessAssignments] ([PrincipalType], [PrincipalKey]);
END
GO
IF OBJECT_ID(N'dbo.AccessModules', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[AccessModules] (
        [ModuleKey]       NVARCHAR(60) NOT NULL,
        [Label]           NVARCHAR(150) NOT NULL,
        [GroupName]       NVARCHAR(100) NULL,
        [Description]     NVARCHAR(400) NULL,
        [AiActions]       NVARCHAR(1000) NULL,
        [Restricted]      BIT NOT NULL,
        [IsFixed]         BIT NOT NULL CONSTRAINT [DF_AccessModules_Fixed] DEFAULT ((0)),
        [SortOrder]       INT NOT NULL CONSTRAINT [DF_AccessModules_Sort] DEFAULT ((0)),
        [UpdatedBy]       NVARCHAR(200) NULL,
        [UpdatedDate]     DATETIME NOT NULL CONSTRAINT [DF_AccessModules_Updated] DEFAULT (getdate()),
        [NeedsApproval]   BIT NOT NULL CONSTRAINT [DF_AccessModules_NeedsApproval] DEFAULT ((0)),
        [MaxFiles]        INT NULL,
        PRIMARY KEY CLUSTERED ([ModuleKey])
    );
END
GO
IF OBJECT_ID(N'dbo.AccessAudit', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[AccessAudit] (
        [AuditId]   BIGINT IDENTITY(1,1) NOT NULL,
        [At]        DATETIME NOT NULL CONSTRAINT [DF_AccessAudit_At] DEFAULT (getdate()),
        [Actor]     NVARCHAR(200) NULL,
        [Action]    NVARCHAR(60) NOT NULL,
        [Detail]    NVARCHAR(1000) NULL,
        PRIMARY KEY CLUSTERED ([AuditId])
    );
END
GO
IF OBJECT_ID(N'dbo.AccessLog', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[AccessLog] (
        [LogId]          BIGINT IDENTITY(1,1) NOT NULL,
        [At]             DATETIME NOT NULL CONSTRAINT [DF_AccessLog_At] DEFAULT (getdate()),
        [UserObjectId]   NVARCHAR(100) NULL,
        [UserName]       NVARCHAR(200) NULL,
        [UserEmail]      NVARCHAR(200) NULL,
        [ModuleKey]      NVARCHAR(60) NOT NULL,
        [Allowed]        BIT NOT NULL,
        [Channel]        NVARCHAR(30) NULL,
        [Via]            NVARCHAR(120) NULL,
        PRIMARY KEY CLUSTERED ([LogId])
    );
    CREATE NONCLUSTERED INDEX [IX_AccessLog_At] ON dbo.[AccessLog] ([At] DESC);
    CREATE NONCLUSTERED INDEX [IX_AccessLog_User] ON dbo.[AccessLog] ([UserObjectId], [At] DESC);
END
GO
IF OBJECT_ID(N'dbo.KnowledgeSearchAudit', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[KnowledgeSearchAudit] (
        [AuditId]          INT IDENTITY(1,1) NOT NULL,
        [Timestamp]        DATETIME2 NULL DEFAULT (getdate()),
        [UserEmail]        NVARCHAR(320) NULL,
        [UserObjectId]     NVARCHAR(64) NULL,
        [Query]            NVARCHAR(2000) NULL,
        [Filters]          NVARCHAR(1000) NULL,
        [Status]           NVARCHAR(50) NULL,
        [ResultCount]      INT NULL,
        [ReturnedFiles]    NVARCHAR(MAX) NULL,
        [IndexName]        NVARCHAR(200) NULL,
        [ResponseTimeMS]   INT NULL,
        PRIMARY KEY CLUSTERED ([AuditId])
    );
END
GO
IF OBJECT_ID(N'dbo.LDDocuments', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[LDDocuments] (
        [DocumentId]      INT IDENTITY(1,1) NOT NULL,
        [UploadedAt]      DATETIME2 NULL DEFAULT (getdate()),
        [UserEmail]       NVARCHAR(320) NULL,
        [UserObjectId]    NVARCHAR(64) NULL,
        [FileName]        NVARCHAR(400) NULL,
        [ContentType]     NVARCHAR(100) NULL,
        [SizeBytes]       BIGINT NULL,
        [Sha256]          CHAR(64) NULL,
        [Content]         VARBINARY(MAX) NULL,
        [ExtractedJson]   NVARCHAR(MAX) NULL,
        PRIMARY KEY CLUSTERED ([DocumentId])
    );
END
GO
IF OBJECT_ID(N'dbo.LDCalculationAudit', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[LDCalculationAudit] (
        [AuditId]          INT IDENTITY(1,1) NOT NULL,
        [Timestamp]        DATETIME2 NULL DEFAULT (getdate()),
        [EventType]        NVARCHAR(40) NOT NULL,
        [UserEmail]        NVARCHAR(320) NULL,
        [UserObjectId]     NVARCHAR(64) NULL,
        [UserName]         NVARCHAR(200) NULL,
        [ConversationId]   NVARCHAR(400) NULL,
        [DocumentId]       INT NULL,
        [PONumber]         NVARCHAR(200) NULL,
        [VendorName]       NVARCHAR(400) NULL,
        [Currency]         NVARCHAR(10) NULL,
        [BaseValue]        DECIMAL(18,2) NULL,
        [TotalLD]          DECIMAL(18,2) NULL,
        [NetPayable]       DECIMAL(18,2) NULL,
        [NetDelayDays]     INT NULL,
        [InputsJson]       NVARCHAR(MAX) NULL,
        [ResultJson]       NVARCHAR(MAX) NULL,
        [EngineVersion]    NVARCHAR(20) NULL,
        [Notes]            NVARCHAR(1000) NULL,
        PRIMARY KEY CLUSTERED ([AuditId])
    );
END
GO
IF OBJECT_ID(N'dbo.PptDecks', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[PptDecks] (
        [DeckId]           INT IDENTITY(1,1) NOT NULL,
        [CreatedAt]        DATETIME2 NULL DEFAULT (getdate()),
        [UserEmail]        NVARCHAR(320) NULL,
        [UserObjectId]     NVARCHAR(64) NULL,
        [ConversationId]   NVARCHAR(400) NULL,
        [Request]          NVARCHAR(MAX) NULL,
        [SourcesJson]      NVARCHAR(MAX) NULL,
        [PlanJson]         NVARCHAR(MAX) NULL,
        [SlideCount]       INT NULL,
        [ImageCount]       INT NULL,
        [WarningsJson]     NVARCHAR(MAX) NULL,
        [FileName]         NVARCHAR(400) NULL,
        [Content]          VARBINARY(MAX) NULL,
        [RevisionOf]       INT NULL,
        [ExportedAt]       DATETIME2 NULL,
        PRIMARY KEY CLUSTERED ([DeckId])
    );
END
GO
IF OBJECT_ID(N'dbo.FlipbookJobs', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.[FlipbookJobs] (
        [Id]                  UNIQUEIDENTIFIER NOT NULL,
        [FileName]            NVARCHAR(500) NOT NULL,
        [OriginalPath]        NVARCHAR(1000) NULL,
        [FlipbookPath]        NVARCHAR(1000) NULL,
        [TotalPages]          INT NULL,
        [Status]              NVARCHAR(50) NULL,
        [ErrorMessage]        NVARCHAR(MAX) NULL,
        [CreatedDate]         DATETIME NULL DEFAULT (getdate()),
        [CompletedDate]       DATETIME NULL,
        [UserName]            NVARCHAR(200) NULL,
        [UserEmail]           NVARCHAR(320) NULL,
        [UserObjectId]        NVARCHAR(100) NULL,
        [Channel]             NVARCHAR(50) NULL,
        [FileType]            NVARCHAR(20) NULL,
        [FileSizeBytes]       BIGINT NULL,
        [PasswordProtected]   BIT NULL,
        [PasswordAttempts]    INT NULL,
        [ViewerUrl]           NVARCHAR(1000) NULL,
        [UpdatedDate]         DATETIME NULL,
        [Title]               NVARCHAR(200) NULL,
        [ConversationId]      NVARCHAR(400) NULL,
        [SourceSha256]        CHAR(64) NULL,
        [ConversionEngine]    NVARCHAR(50) NULL,
        [ProcessingMs]        INT NULL,
        [DownloadAllowed]     BIT NULL,
        [ClientIp]            NVARCHAR(64) NULL,
        [UserAgent]           NVARCHAR(400) NULL,
        [ViewCount]           INT NOT NULL CONSTRAINT [DF_FlipbookJobs_ViewCount] DEFAULT ((0)),
        [LastViewedDate]      DATETIME NULL,
        [ExpiresDate]         DATETIME NULL,
        [DeletedDate]         DATETIME NULL,
        PRIMARY KEY CLUSTERED ([Id])
    );
    CREATE NONCLUSTERED INDEX [IX_FlipbookJobs_User_Created] ON dbo.[FlipbookJobs] ([UserObjectId], [CreatedDate] DESC) INCLUDE ([Status], [CompletedDate], [TotalPages]);
END
GO

/* -------------------------------------------------------------------------------------
   2. Missing columns on tables that already exist
   ------------------------------------------------------------------------------------- */
-- BotState
IF COL_LENGTH(N'dbo.BotState', N'Id') IS NULL
    ALTER TABLE dbo.[BotState] ADD [Id] NVARCHAR(450) NULL;
IF COL_LENGTH(N'dbo.BotState', N'State') IS NULL
    ALTER TABLE dbo.[BotState] ADD [State] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.BotState', N'UpdatedAt') IS NULL
    ALTER TABLE dbo.[BotState] ADD [UpdatedAt] DATETIME2 NULL DEFAULT (getdate());
GO
-- ActiveSessions
IF COL_LENGTH(N'dbo.ActiveSessions', N'Email') IS NULL
    ALTER TABLE dbo.[ActiveSessions] ADD [Email] NVARCHAR(256) NULL;
IF COL_LENGTH(N'dbo.ActiveSessions', N'SessionData') IS NULL
    ALTER TABLE dbo.[ActiveSessions] ADD [SessionData] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.ActiveSessions', N'UpdatedAt') IS NULL
    ALTER TABLE dbo.[ActiveSessions] ADD [UpdatedAt] DATETIME2 NULL DEFAULT (getdate());
GO
-- ChatLogs
IF COL_LENGTH(N'dbo.ChatLogs', N'Email') IS NULL
    ALTER TABLE dbo.[ChatLogs] ADD [Email] NVARCHAR(256) NULL;
IF COL_LENGTH(N'dbo.ChatLogs', N'UserMessage') IS NULL
    ALTER TABLE dbo.[ChatLogs] ADD [UserMessage] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.ChatLogs', N'ViraResponse') IS NULL
    ALTER TABLE dbo.[ChatLogs] ADD [ViraResponse] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.ChatLogs', N'Timestamp') IS NULL
    ALTER TABLE dbo.[ChatLogs] ADD [Timestamp] DATETIME2 NULL DEFAULT (getdate());
IF COL_LENGTH(N'dbo.ChatLogs', N'Classification') IS NULL
    ALTER TABLE dbo.[ChatLogs] ADD [Classification] NVARCHAR(256) NULL;
GO
-- UserFeedback
IF COL_LENGTH(N'dbo.UserFeedback', N'Email') IS NULL
    ALTER TABLE dbo.[UserFeedback] ADD [Email] NVARCHAR(256) NULL;
IF COL_LENGTH(N'dbo.UserFeedback', N'Rating') IS NULL
    ALTER TABLE dbo.[UserFeedback] ADD [Rating] NVARCHAR(50) NULL;
IF COL_LENGTH(N'dbo.UserFeedback', N'Comments') IS NULL
    ALTER TABLE dbo.[UserFeedback] ADD [Comments] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.UserFeedback', N'ConversationId') IS NULL
    ALTER TABLE dbo.[UserFeedback] ADD [ConversationId] NVARCHAR(256) NULL;
IF COL_LENGTH(N'dbo.UserFeedback', N'ConversationHistory') IS NULL
    ALTER TABLE dbo.[UserFeedback] ADD [ConversationHistory] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.UserFeedback', N'IsEdited') IS NULL
    ALTER TABLE dbo.[UserFeedback] ADD [IsEdited] BIT NULL DEFAULT ((0));
IF COL_LENGTH(N'dbo.UserFeedback', N'EditedAt') IS NULL
    ALTER TABLE dbo.[UserFeedback] ADD [EditedAt] DATETIME2 NULL;
IF COL_LENGTH(N'dbo.UserFeedback', N'Timestamp') IS NULL
    ALTER TABLE dbo.[UserFeedback] ADD [Timestamp] DATETIME2 NULL DEFAULT (getdate());
GO
-- BotLogs
IF COL_LENGTH(N'dbo.BotLogs', N'Timestamp') IS NULL
    ALTER TABLE dbo.[BotLogs] ADD [Timestamp] DATETIME2 NULL DEFAULT (getdate());
IF COL_LENGTH(N'dbo.BotLogs', N'Level') IS NULL
    ALTER TABLE dbo.[BotLogs] ADD [Level] NVARCHAR(50) NULL;
IF COL_LENGTH(N'dbo.BotLogs', N'Logger') IS NULL
    ALTER TABLE dbo.[BotLogs] ADD [Logger] NVARCHAR(100) NULL;
IF COL_LENGTH(N'dbo.BotLogs', N'Message') IS NULL
    ALTER TABLE dbo.[BotLogs] ADD [Message] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.BotLogs', N'Exception') IS NULL
    ALTER TABLE dbo.[BotLogs] ADD [Exception] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.BotLogs', N'ApiEndpoint') IS NULL
    ALTER TABLE dbo.[BotLogs] ADD [ApiEndpoint] NVARCHAR(250) NULL;
IF COL_LENGTH(N'dbo.BotLogs', N'ResponseTimeMS') IS NULL
    ALTER TABLE dbo.[BotLogs] ADD [ResponseTimeMS] INT NULL;
IF COL_LENGTH(N'dbo.BotLogs', N'Status') IS NULL
    ALTER TABLE dbo.[BotLogs] ADD [Status] NVARCHAR(50) NULL;
GO
-- WebUserPreferences
IF COL_LENGTH(N'dbo.WebUserPreferences', N'UserObjectId') IS NULL
    ALTER TABLE dbo.[WebUserPreferences] ADD [UserObjectId] NVARCHAR(100) NULL;
IF COL_LENGTH(N'dbo.WebUserPreferences', N'Favorites') IS NULL
    ALTER TABLE dbo.[WebUserPreferences] ADD [Favorites] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.WebUserPreferences', N'UpdatedDate') IS NULL
    ALTER TABLE dbo.[WebUserPreferences] ADD [UpdatedDate] DATETIME NOT NULL CONSTRAINT [DF_WebUserPreferences_Updated] DEFAULT (getdate());
IF COL_LENGTH(N'dbo.WebUserPreferences', N'Language') IS NULL
    ALTER TABLE dbo.[WebUserPreferences] ADD [Language] NVARCHAR(10) NULL;
IF COL_LENGTH(N'dbo.WebUserPreferences', N'MenuLayout') IS NULL
    ALTER TABLE dbo.[WebUserPreferences] ADD [MenuLayout] NVARCHAR(12) NULL;
IF COL_LENGTH(N'dbo.WebUserPreferences', N'AccentColor') IS NULL
    ALTER TABLE dbo.[WebUserPreferences] ADD [AccentColor] NVARCHAR(9) NULL;
IF COL_LENGTH(N'dbo.WebUserPreferences', N'Theme') IS NULL
    ALTER TABLE dbo.[WebUserPreferences] ADD [Theme] NVARCHAR(8) NULL;
GO
-- WebChatMessages
IF COL_LENGTH(N'dbo.WebChatMessages', N'ConversationId') IS NULL
    ALTER TABLE dbo.[WebChatMessages] ADD [ConversationId] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.WebChatMessages', N'UserObjectId') IS NULL
    ALTER TABLE dbo.[WebChatMessages] ADD [UserObjectId] NVARCHAR(100) NULL;
IF COL_LENGTH(N'dbo.WebChatMessages', N'ActivityId') IS NULL
    ALTER TABLE dbo.[WebChatMessages] ADD [ActivityId] NVARCHAR(100) NULL;
IF COL_LENGTH(N'dbo.WebChatMessages', N'FromUser') IS NULL
    ALTER TABLE dbo.[WebChatMessages] ADD [FromUser] BIT NULL;
IF COL_LENGTH(N'dbo.WebChatMessages', N'ActivityJson') IS NULL
    ALTER TABLE dbo.[WebChatMessages] ADD [ActivityJson] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.WebChatMessages', N'CreatedDate') IS NULL
    ALTER TABLE dbo.[WebChatMessages] ADD [CreatedDate] DATETIME NOT NULL CONSTRAINT [DF_WebChatMessages_Created] DEFAULT (getdate());
IF COL_LENGTH(N'dbo.WebChatMessages', N'UpdatedDate') IS NULL
    ALTER TABLE dbo.[WebChatMessages] ADD [UpdatedDate] DATETIME NULL;
GO
-- AccessRoles
IF COL_LENGTH(N'dbo.AccessRoles', N'Name') IS NULL
    ALTER TABLE dbo.[AccessRoles] ADD [Name] NVARCHAR(100) NULL;
IF COL_LENGTH(N'dbo.AccessRoles', N'Description') IS NULL
    ALTER TABLE dbo.[AccessRoles] ADD [Description] NVARCHAR(400) NULL;
IF COL_LENGTH(N'dbo.AccessRoles', N'CreatedBy') IS NULL
    ALTER TABLE dbo.[AccessRoles] ADD [CreatedBy] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessRoles', N'CreatedDate') IS NULL
    ALTER TABLE dbo.[AccessRoles] ADD [CreatedDate] DATETIME NOT NULL CONSTRAINT [DF_AccessRoles_Created] DEFAULT (getdate());
GO
-- AccessRolePermissions
IF COL_LENGTH(N'dbo.AccessRolePermissions', N'RoleId') IS NULL
    ALTER TABLE dbo.[AccessRolePermissions] ADD [RoleId] INT NULL;
IF COL_LENGTH(N'dbo.AccessRolePermissions', N'Permission') IS NULL
    ALTER TABLE dbo.[AccessRolePermissions] ADD [Permission] NVARCHAR(60) NULL;
GO
-- AccessAssignments
IF COL_LENGTH(N'dbo.AccessAssignments', N'RoleId') IS NULL
    ALTER TABLE dbo.[AccessAssignments] ADD [RoleId] INT NULL;
IF COL_LENGTH(N'dbo.AccessAssignments', N'PrincipalType') IS NULL
    ALTER TABLE dbo.[AccessAssignments] ADD [PrincipalType] NVARCHAR(12) NULL;
IF COL_LENGTH(N'dbo.AccessAssignments', N'PrincipalKey') IS NULL
    ALTER TABLE dbo.[AccessAssignments] ADD [PrincipalKey] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessAssignments', N'DisplayName') IS NULL
    ALTER TABLE dbo.[AccessAssignments] ADD [DisplayName] NVARCHAR(300) NULL;
IF COL_LENGTH(N'dbo.AccessAssignments', N'Detail') IS NULL
    ALTER TABLE dbo.[AccessAssignments] ADD [Detail] NVARCHAR(300) NULL;
IF COL_LENGTH(N'dbo.AccessAssignments', N'CreatedBy') IS NULL
    ALTER TABLE dbo.[AccessAssignments] ADD [CreatedBy] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessAssignments', N'CreatedDate') IS NULL
    ALTER TABLE dbo.[AccessAssignments] ADD [CreatedDate] DATETIME NOT NULL CONSTRAINT [DF_AccessAssignments_Created] DEFAULT (getdate());
IF COL_LENGTH(N'dbo.AccessAssignments', N'ExpiresAt') IS NULL
    ALTER TABLE dbo.[AccessAssignments] ADD [ExpiresAt] DATETIME NULL;
IF COL_LENGTH(N'dbo.AccessAssignments', N'ExpiryLogged') IS NULL
    ALTER TABLE dbo.[AccessAssignments] ADD [ExpiryLogged] BIT NOT NULL CONSTRAINT [DF_AccessAssignments_ExpiryLogged] DEFAULT ((0));
IF COL_LENGTH(N'dbo.AccessAssignments', N'Note') IS NULL
    ALTER TABLE dbo.[AccessAssignments] ADD [Note] NVARCHAR(400) NULL;
GO
-- AccessGrants
IF COL_LENGTH(N'dbo.AccessGrants', N'ModuleKey') IS NULL
    ALTER TABLE dbo.[AccessGrants] ADD [ModuleKey] NVARCHAR(60) NULL;
IF COL_LENGTH(N'dbo.AccessGrants', N'PrincipalType') IS NULL
    ALTER TABLE dbo.[AccessGrants] ADD [PrincipalType] NVARCHAR(12) NULL;
IF COL_LENGTH(N'dbo.AccessGrants', N'PrincipalKey') IS NULL
    ALTER TABLE dbo.[AccessGrants] ADD [PrincipalKey] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessGrants', N'DisplayName') IS NULL
    ALTER TABLE dbo.[AccessGrants] ADD [DisplayName] NVARCHAR(300) NULL;
IF COL_LENGTH(N'dbo.AccessGrants', N'Detail') IS NULL
    ALTER TABLE dbo.[AccessGrants] ADD [Detail] NVARCHAR(300) NULL;
IF COL_LENGTH(N'dbo.AccessGrants', N'ExpiresAt') IS NULL
    ALTER TABLE dbo.[AccessGrants] ADD [ExpiresAt] DATETIME NULL;
IF COL_LENGTH(N'dbo.AccessGrants', N'ExpiryLogged') IS NULL
    ALTER TABLE dbo.[AccessGrants] ADD [ExpiryLogged] BIT NOT NULL CONSTRAINT [DF_AccessGrants_ExpiryLogged] DEFAULT ((0));
IF COL_LENGTH(N'dbo.AccessGrants', N'RequestId') IS NULL
    ALTER TABLE dbo.[AccessGrants] ADD [RequestId] INT NULL;
IF COL_LENGTH(N'dbo.AccessGrants', N'Note') IS NULL
    ALTER TABLE dbo.[AccessGrants] ADD [Note] NVARCHAR(400) NULL;
IF COL_LENGTH(N'dbo.AccessGrants', N'CreatedBy') IS NULL
    ALTER TABLE dbo.[AccessGrants] ADD [CreatedBy] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessGrants', N'CreatedDate') IS NULL
    ALTER TABLE dbo.[AccessGrants] ADD [CreatedDate] DATETIME NOT NULL CONSTRAINT [DF_AccessGrants_Created] DEFAULT (getdate());
GO
-- AccessModules
IF COL_LENGTH(N'dbo.AccessModules', N'ModuleKey') IS NULL
    ALTER TABLE dbo.[AccessModules] ADD [ModuleKey] NVARCHAR(60) NULL;
IF COL_LENGTH(N'dbo.AccessModules', N'Label') IS NULL
    ALTER TABLE dbo.[AccessModules] ADD [Label] NVARCHAR(150) NULL;
IF COL_LENGTH(N'dbo.AccessModules', N'GroupName') IS NULL
    ALTER TABLE dbo.[AccessModules] ADD [GroupName] NVARCHAR(100) NULL;
IF COL_LENGTH(N'dbo.AccessModules', N'Description') IS NULL
    ALTER TABLE dbo.[AccessModules] ADD [Description] NVARCHAR(400) NULL;
IF COL_LENGTH(N'dbo.AccessModules', N'AiActions') IS NULL
    ALTER TABLE dbo.[AccessModules] ADD [AiActions] NVARCHAR(1000) NULL;
IF COL_LENGTH(N'dbo.AccessModules', N'Restricted') IS NULL
    ALTER TABLE dbo.[AccessModules] ADD [Restricted] BIT NULL;
IF COL_LENGTH(N'dbo.AccessModules', N'IsFixed') IS NULL
    ALTER TABLE dbo.[AccessModules] ADD [IsFixed] BIT NOT NULL CONSTRAINT [DF_AccessModules_Fixed] DEFAULT ((0));
IF COL_LENGTH(N'dbo.AccessModules', N'SortOrder') IS NULL
    ALTER TABLE dbo.[AccessModules] ADD [SortOrder] INT NOT NULL CONSTRAINT [DF_AccessModules_Sort] DEFAULT ((0));
IF COL_LENGTH(N'dbo.AccessModules', N'UpdatedBy') IS NULL
    ALTER TABLE dbo.[AccessModules] ADD [UpdatedBy] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessModules', N'UpdatedDate') IS NULL
    ALTER TABLE dbo.[AccessModules] ADD [UpdatedDate] DATETIME NOT NULL CONSTRAINT [DF_AccessModules_Updated] DEFAULT (getdate());
IF COL_LENGTH(N'dbo.AccessModules', N'NeedsApproval') IS NULL
    ALTER TABLE dbo.[AccessModules] ADD [NeedsApproval] BIT NOT NULL CONSTRAINT [DF_AccessModules_NeedsApproval] DEFAULT ((0));
IF COL_LENGTH(N'dbo.AccessModules', N'MaxFiles') IS NULL
    ALTER TABLE dbo.[AccessModules] ADD [MaxFiles] INT NULL;
GO
-- AccessRequests
IF COL_LENGTH(N'dbo.AccessRequests', N'UserObjectId') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [UserObjectId] NVARCHAR(100) NULL;
IF COL_LENGTH(N'dbo.AccessRequests', N'UserName') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [UserName] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessRequests', N'UserEmail') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [UserEmail] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessRequests', N'Department') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [Department] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessRequests', N'ModuleKey') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [ModuleKey] NVARCHAR(60) NULL;
IF COL_LENGTH(N'dbo.AccessRequests', N'Reason') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [Reason] NVARCHAR(1000) NULL;
IF COL_LENGTH(N'dbo.AccessRequests', N'RequestedUntil') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [RequestedUntil] DATETIME NULL;
IF COL_LENGTH(N'dbo.AccessRequests', N'Status') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [Status] NVARCHAR(12) NULL;
IF COL_LENGTH(N'dbo.AccessRequests', N'DecidedBy') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [DecidedBy] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessRequests', N'DecidedDate') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [DecidedDate] DATETIME NULL;
IF COL_LENGTH(N'dbo.AccessRequests', N'DecisionNote') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [DecisionNote] NVARCHAR(400) NULL;
IF COL_LENGTH(N'dbo.AccessRequests', N'GrantedUntil') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [GrantedUntil] DATETIME NULL;
IF COL_LENGTH(N'dbo.AccessRequests', N'CreatedDate') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [CreatedDate] DATETIME NOT NULL CONSTRAINT [DF_AccessRequests_Created] DEFAULT (getdate());
IF COL_LENGTH(N'dbo.AccessRequests', N'EmailedAt') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [EmailedAt] DATETIME NULL;
IF COL_LENGTH(N'dbo.AccessRequests', N'EmailStatus') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [EmailStatus] NVARCHAR(300) NULL;
IF COL_LENGTH(N'dbo.AccessRequests', N'Round') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [Round] INT NOT NULL CONSTRAINT [DF_AccessRequests_Round] DEFAULT ((1));
IF COL_LENGTH(N'dbo.AccessRequests', N'ManagerOid') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [ManagerOid] NVARCHAR(64) NULL;
IF COL_LENGTH(N'dbo.AccessRequests', N'ManagerEmail') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [ManagerEmail] NVARCHAR(320) NULL;
IF COL_LENGTH(N'dbo.AccessRequests', N'ManagerName') IS NULL
    ALTER TABLE dbo.[AccessRequests] ADD [ManagerName] NVARCHAR(300) NULL;
GO
-- AccessRequestFiles
IF COL_LENGTH(N'dbo.AccessRequestFiles', N'RequestId') IS NULL
    ALTER TABLE dbo.[AccessRequestFiles] ADD [RequestId] INT NULL;
IF COL_LENGTH(N'dbo.AccessRequestFiles', N'Round') IS NULL
    ALTER TABLE dbo.[AccessRequestFiles] ADD [Round] INT NULL;
IF COL_LENGTH(N'dbo.AccessRequestFiles', N'FileName') IS NULL
    ALTER TABLE dbo.[AccessRequestFiles] ADD [FileName] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessRequestFiles', N'ContentType') IS NULL
    ALTER TABLE dbo.[AccessRequestFiles] ADD [ContentType] NVARCHAR(60) NULL;
IF COL_LENGTH(N'dbo.AccessRequestFiles', N'SizeBytes') IS NULL
    ALTER TABLE dbo.[AccessRequestFiles] ADD [SizeBytes] INT NULL;
IF COL_LENGTH(N'dbo.AccessRequestFiles', N'Data') IS NULL
    ALTER TABLE dbo.[AccessRequestFiles] ADD [Data] VARBINARY(MAX) NULL;
IF COL_LENGTH(N'dbo.AccessRequestFiles', N'UploadedBy') IS NULL
    ALTER TABLE dbo.[AccessRequestFiles] ADD [UploadedBy] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessRequestFiles', N'CreatedDate') IS NULL
    ALTER TABLE dbo.[AccessRequestFiles] ADD [CreatedDate] DATETIME NOT NULL CONSTRAINT [DF_AccessRequestFiles_Created] DEFAULT (getdate());
GO
-- AccessRequestEvents
IF COL_LENGTH(N'dbo.AccessRequestEvents', N'RequestId') IS NULL
    ALTER TABLE dbo.[AccessRequestEvents] ADD [RequestId] INT NULL;
IF COL_LENGTH(N'dbo.AccessRequestEvents', N'At') IS NULL
    ALTER TABLE dbo.[AccessRequestEvents] ADD [At] DATETIME NOT NULL CONSTRAINT [DF_AccessRequestEvents_At] DEFAULT (getdate());
IF COL_LENGTH(N'dbo.AccessRequestEvents', N'Kind') IS NULL
    ALTER TABLE dbo.[AccessRequestEvents] ADD [Kind] NVARCHAR(20) NULL;
IF COL_LENGTH(N'dbo.AccessRequestEvents', N'Actor') IS NULL
    ALTER TABLE dbo.[AccessRequestEvents] ADD [Actor] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessRequestEvents', N'ActorName') IS NULL
    ALTER TABLE dbo.[AccessRequestEvents] ADD [ActorName] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessRequestEvents', N'Note') IS NULL
    ALTER TABLE dbo.[AccessRequestEvents] ADD [Note] NVARCHAR(1000) NULL;
GO
-- AccessAudit
IF COL_LENGTH(N'dbo.AccessAudit', N'At') IS NULL
    ALTER TABLE dbo.[AccessAudit] ADD [At] DATETIME NOT NULL CONSTRAINT [DF_AccessAudit_At] DEFAULT (getdate());
IF COL_LENGTH(N'dbo.AccessAudit', N'Actor') IS NULL
    ALTER TABLE dbo.[AccessAudit] ADD [Actor] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessAudit', N'Action') IS NULL
    ALTER TABLE dbo.[AccessAudit] ADD [Action] NVARCHAR(60) NULL;
IF COL_LENGTH(N'dbo.AccessAudit', N'Detail') IS NULL
    ALTER TABLE dbo.[AccessAudit] ADD [Detail] NVARCHAR(1000) NULL;
GO
-- AccessLog
IF COL_LENGTH(N'dbo.AccessLog', N'At') IS NULL
    ALTER TABLE dbo.[AccessLog] ADD [At] DATETIME NOT NULL CONSTRAINT [DF_AccessLog_At] DEFAULT (getdate());
IF COL_LENGTH(N'dbo.AccessLog', N'UserObjectId') IS NULL
    ALTER TABLE dbo.[AccessLog] ADD [UserObjectId] NVARCHAR(100) NULL;
IF COL_LENGTH(N'dbo.AccessLog', N'UserName') IS NULL
    ALTER TABLE dbo.[AccessLog] ADD [UserName] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessLog', N'UserEmail') IS NULL
    ALTER TABLE dbo.[AccessLog] ADD [UserEmail] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AccessLog', N'ModuleKey') IS NULL
    ALTER TABLE dbo.[AccessLog] ADD [ModuleKey] NVARCHAR(60) NULL;
IF COL_LENGTH(N'dbo.AccessLog', N'Allowed') IS NULL
    ALTER TABLE dbo.[AccessLog] ADD [Allowed] BIT NULL;
IF COL_LENGTH(N'dbo.AccessLog', N'Channel') IS NULL
    ALTER TABLE dbo.[AccessLog] ADD [Channel] NVARCHAR(30) NULL;
IF COL_LENGTH(N'dbo.AccessLog', N'Via') IS NULL
    ALTER TABLE dbo.[AccessLog] ADD [Via] NVARCHAR(120) NULL;
GO
-- AppFeedback
IF COL_LENGTH(N'dbo.AppFeedback', N'CreatedDate') IS NULL
    ALTER TABLE dbo.[AppFeedback] ADD [CreatedDate] DATETIME NOT NULL CONSTRAINT [DF_AppFeedback_Created] DEFAULT (getdate());
IF COL_LENGTH(N'dbo.AppFeedback', N'UserObjectId') IS NULL
    ALTER TABLE dbo.[AppFeedback] ADD [UserObjectId] NVARCHAR(100) NULL;
IF COL_LENGTH(N'dbo.AppFeedback', N'UserName') IS NULL
    ALTER TABLE dbo.[AppFeedback] ADD [UserName] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AppFeedback', N'UserEmail') IS NULL
    ALTER TABLE dbo.[AppFeedback] ADD [UserEmail] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AppFeedback', N'Rating') IS NULL
    ALTER TABLE dbo.[AppFeedback] ADD [Rating] TINYINT NULL;
IF COL_LENGTH(N'dbo.AppFeedback', N'Kind') IS NULL
    ALTER TABLE dbo.[AppFeedback] ADD [Kind] NVARCHAR(12) NULL;
IF COL_LENGTH(N'dbo.AppFeedback', N'Area') IS NULL
    ALTER TABLE dbo.[AppFeedback] ADD [Area] NVARCHAR(30) NULL;
IF COL_LENGTH(N'dbo.AppFeedback', N'Tags') IS NULL
    ALTER TABLE dbo.[AppFeedback] ADD [Tags] NVARCHAR(500) NULL;
IF COL_LENGTH(N'dbo.AppFeedback', N'Comment') IS NULL
    ALTER TABLE dbo.[AppFeedback] ADD [Comment] NVARCHAR(2000) NULL;
IF COL_LENGTH(N'dbo.AppFeedback', N'Recommendation') IS NULL
    ALTER TABLE dbo.[AppFeedback] ADD [Recommendation] NVARCHAR(2000) NULL;
IF COL_LENGTH(N'dbo.AppFeedback', N'Status') IS NULL
    ALTER TABLE dbo.[AppFeedback] ADD [Status] NVARCHAR(12) NOT NULL CONSTRAINT [DF_AppFeedback_Status] DEFAULT ('new');
IF COL_LENGTH(N'dbo.AppFeedback', N'Reply') IS NULL
    ALTER TABLE dbo.[AppFeedback] ADD [Reply] NVARCHAR(1500) NULL;
IF COL_LENGTH(N'dbo.AppFeedback', N'RepliedBy') IS NULL
    ALTER TABLE dbo.[AppFeedback] ADD [RepliedBy] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AppFeedback', N'RepliedDate') IS NULL
    ALTER TABLE dbo.[AppFeedback] ADD [RepliedDate] DATETIME NULL;
IF COL_LENGTH(N'dbo.AppFeedback', N'UpdatedBy') IS NULL
    ALTER TABLE dbo.[AppFeedback] ADD [UpdatedBy] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AppFeedback', N'UpdatedDate') IS NULL
    ALTER TABLE dbo.[AppFeedback] ADD [UpdatedDate] DATETIME NULL;
GO
-- AppFeedbackEmails
IF COL_LENGTH(N'dbo.AppFeedbackEmails', N'FeedbackId') IS NULL
    ALTER TABLE dbo.[AppFeedbackEmails] ADD [FeedbackId] INT NULL;
IF COL_LENGTH(N'dbo.AppFeedbackEmails', N'At') IS NULL
    ALTER TABLE dbo.[AppFeedbackEmails] ADD [At] DATETIME NOT NULL CONSTRAINT [DF_AppFeedbackEmails_At] DEFAULT (getdate());
IF COL_LENGTH(N'dbo.AppFeedbackEmails', N'Kind') IS NULL
    ALTER TABLE dbo.[AppFeedbackEmails] ADD [Kind] NVARCHAR(12) NULL;
IF COL_LENGTH(N'dbo.AppFeedbackEmails', N'ToEmail') IS NULL
    ALTER TABLE dbo.[AppFeedbackEmails] ADD [ToEmail] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AppFeedbackEmails', N'FromEmail') IS NULL
    ALTER TABLE dbo.[AppFeedbackEmails] ADD [FromEmail] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.AppFeedbackEmails', N'Subject') IS NULL
    ALTER TABLE dbo.[AppFeedbackEmails] ADD [Subject] NVARCHAR(300) NULL;
IF COL_LENGTH(N'dbo.AppFeedbackEmails', N'Result') IS NULL
    ALTER TABLE dbo.[AppFeedbackEmails] ADD [Result] NVARCHAR(300) NULL;
IF COL_LENGTH(N'dbo.AppFeedbackEmails', N'Actor') IS NULL
    ALTER TABLE dbo.[AppFeedbackEmails] ADD [Actor] NVARCHAR(200) NULL;
GO
-- KnowledgeSearchAudit
IF COL_LENGTH(N'dbo.KnowledgeSearchAudit', N'Timestamp') IS NULL
    ALTER TABLE dbo.[KnowledgeSearchAudit] ADD [Timestamp] DATETIME2 NULL DEFAULT (getdate());
IF COL_LENGTH(N'dbo.KnowledgeSearchAudit', N'UserEmail') IS NULL
    ALTER TABLE dbo.[KnowledgeSearchAudit] ADD [UserEmail] NVARCHAR(320) NULL;
IF COL_LENGTH(N'dbo.KnowledgeSearchAudit', N'UserObjectId') IS NULL
    ALTER TABLE dbo.[KnowledgeSearchAudit] ADD [UserObjectId] NVARCHAR(64) NULL;
IF COL_LENGTH(N'dbo.KnowledgeSearchAudit', N'Query') IS NULL
    ALTER TABLE dbo.[KnowledgeSearchAudit] ADD [Query] NVARCHAR(2000) NULL;
IF COL_LENGTH(N'dbo.KnowledgeSearchAudit', N'Filters') IS NULL
    ALTER TABLE dbo.[KnowledgeSearchAudit] ADD [Filters] NVARCHAR(1000) NULL;
IF COL_LENGTH(N'dbo.KnowledgeSearchAudit', N'Status') IS NULL
    ALTER TABLE dbo.[KnowledgeSearchAudit] ADD [Status] NVARCHAR(50) NULL;
IF COL_LENGTH(N'dbo.KnowledgeSearchAudit', N'ResultCount') IS NULL
    ALTER TABLE dbo.[KnowledgeSearchAudit] ADD [ResultCount] INT NULL;
IF COL_LENGTH(N'dbo.KnowledgeSearchAudit', N'ReturnedFiles') IS NULL
    ALTER TABLE dbo.[KnowledgeSearchAudit] ADD [ReturnedFiles] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.KnowledgeSearchAudit', N'IndexName') IS NULL
    ALTER TABLE dbo.[KnowledgeSearchAudit] ADD [IndexName] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.KnowledgeSearchAudit', N'ResponseTimeMS') IS NULL
    ALTER TABLE dbo.[KnowledgeSearchAudit] ADD [ResponseTimeMS] INT NULL;
GO
-- LDDocuments
IF COL_LENGTH(N'dbo.LDDocuments', N'UploadedAt') IS NULL
    ALTER TABLE dbo.[LDDocuments] ADD [UploadedAt] DATETIME2 NULL DEFAULT (getdate());
IF COL_LENGTH(N'dbo.LDDocuments', N'UserEmail') IS NULL
    ALTER TABLE dbo.[LDDocuments] ADD [UserEmail] NVARCHAR(320) NULL;
IF COL_LENGTH(N'dbo.LDDocuments', N'UserObjectId') IS NULL
    ALTER TABLE dbo.[LDDocuments] ADD [UserObjectId] NVARCHAR(64) NULL;
IF COL_LENGTH(N'dbo.LDDocuments', N'FileName') IS NULL
    ALTER TABLE dbo.[LDDocuments] ADD [FileName] NVARCHAR(400) NULL;
IF COL_LENGTH(N'dbo.LDDocuments', N'ContentType') IS NULL
    ALTER TABLE dbo.[LDDocuments] ADD [ContentType] NVARCHAR(100) NULL;
IF COL_LENGTH(N'dbo.LDDocuments', N'SizeBytes') IS NULL
    ALTER TABLE dbo.[LDDocuments] ADD [SizeBytes] BIGINT NULL;
IF COL_LENGTH(N'dbo.LDDocuments', N'Sha256') IS NULL
    ALTER TABLE dbo.[LDDocuments] ADD [Sha256] CHAR(64) NULL;
IF COL_LENGTH(N'dbo.LDDocuments', N'Content') IS NULL
    ALTER TABLE dbo.[LDDocuments] ADD [Content] VARBINARY(MAX) NULL;
IF COL_LENGTH(N'dbo.LDDocuments', N'ExtractedJson') IS NULL
    ALTER TABLE dbo.[LDDocuments] ADD [ExtractedJson] NVARCHAR(MAX) NULL;
GO
-- LDCalculationAudit
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'Timestamp') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [Timestamp] DATETIME2 NULL DEFAULT (getdate());
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'EventType') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [EventType] NVARCHAR(40) NULL;
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'UserEmail') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [UserEmail] NVARCHAR(320) NULL;
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'UserObjectId') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [UserObjectId] NVARCHAR(64) NULL;
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'UserName') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [UserName] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'ConversationId') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [ConversationId] NVARCHAR(400) NULL;
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'DocumentId') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [DocumentId] INT NULL;
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'PONumber') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [PONumber] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'VendorName') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [VendorName] NVARCHAR(400) NULL;
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'Currency') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [Currency] NVARCHAR(10) NULL;
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'BaseValue') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [BaseValue] DECIMAL(18,2) NULL;
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'TotalLD') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [TotalLD] DECIMAL(18,2) NULL;
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'NetPayable') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [NetPayable] DECIMAL(18,2) NULL;
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'NetDelayDays') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [NetDelayDays] INT NULL;
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'InputsJson') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [InputsJson] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'ResultJson') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [ResultJson] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'EngineVersion') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [EngineVersion] NVARCHAR(20) NULL;
IF COL_LENGTH(N'dbo.LDCalculationAudit', N'Notes') IS NULL
    ALTER TABLE dbo.[LDCalculationAudit] ADD [Notes] NVARCHAR(1000) NULL;
GO
-- PptDecks
IF COL_LENGTH(N'dbo.PptDecks', N'CreatedAt') IS NULL
    ALTER TABLE dbo.[PptDecks] ADD [CreatedAt] DATETIME2 NULL DEFAULT (getdate());
IF COL_LENGTH(N'dbo.PptDecks', N'UserEmail') IS NULL
    ALTER TABLE dbo.[PptDecks] ADD [UserEmail] NVARCHAR(320) NULL;
IF COL_LENGTH(N'dbo.PptDecks', N'UserObjectId') IS NULL
    ALTER TABLE dbo.[PptDecks] ADD [UserObjectId] NVARCHAR(64) NULL;
IF COL_LENGTH(N'dbo.PptDecks', N'ConversationId') IS NULL
    ALTER TABLE dbo.[PptDecks] ADD [ConversationId] NVARCHAR(400) NULL;
IF COL_LENGTH(N'dbo.PptDecks', N'Request') IS NULL
    ALTER TABLE dbo.[PptDecks] ADD [Request] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.PptDecks', N'SourcesJson') IS NULL
    ALTER TABLE dbo.[PptDecks] ADD [SourcesJson] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.PptDecks', N'PlanJson') IS NULL
    ALTER TABLE dbo.[PptDecks] ADD [PlanJson] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.PptDecks', N'SlideCount') IS NULL
    ALTER TABLE dbo.[PptDecks] ADD [SlideCount] INT NULL;
IF COL_LENGTH(N'dbo.PptDecks', N'ImageCount') IS NULL
    ALTER TABLE dbo.[PptDecks] ADD [ImageCount] INT NULL;
IF COL_LENGTH(N'dbo.PptDecks', N'WarningsJson') IS NULL
    ALTER TABLE dbo.[PptDecks] ADD [WarningsJson] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.PptDecks', N'FileName') IS NULL
    ALTER TABLE dbo.[PptDecks] ADD [FileName] NVARCHAR(400) NULL;
IF COL_LENGTH(N'dbo.PptDecks', N'Content') IS NULL
    ALTER TABLE dbo.[PptDecks] ADD [Content] VARBINARY(MAX) NULL;
IF COL_LENGTH(N'dbo.PptDecks', N'RevisionOf') IS NULL
    ALTER TABLE dbo.[PptDecks] ADD [RevisionOf] INT NULL;
IF COL_LENGTH(N'dbo.PptDecks', N'ExportedAt') IS NULL
    ALTER TABLE dbo.[PptDecks] ADD [ExportedAt] DATETIME2 NULL;
GO
-- FlipbookJobs
IF COL_LENGTH(N'dbo.FlipbookJobs', N'Id') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [Id] UNIQUEIDENTIFIER NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'FileName') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [FileName] NVARCHAR(500) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'OriginalPath') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [OriginalPath] NVARCHAR(1000) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'FlipbookPath') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [FlipbookPath] NVARCHAR(1000) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'TotalPages') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [TotalPages] INT NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'Status') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [Status] NVARCHAR(50) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'ErrorMessage') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [ErrorMessage] NVARCHAR(MAX) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'CreatedDate') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [CreatedDate] DATETIME NULL DEFAULT (getdate());
IF COL_LENGTH(N'dbo.FlipbookJobs', N'CompletedDate') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [CompletedDate] DATETIME NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'UserName') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [UserName] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'UserEmail') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [UserEmail] NVARCHAR(320) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'UserObjectId') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [UserObjectId] NVARCHAR(100) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'Channel') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [Channel] NVARCHAR(50) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'FileType') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [FileType] NVARCHAR(20) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'FileSizeBytes') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [FileSizeBytes] BIGINT NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'PasswordProtected') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [PasswordProtected] BIT NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'PasswordAttempts') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [PasswordAttempts] INT NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'ViewerUrl') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [ViewerUrl] NVARCHAR(1000) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'UpdatedDate') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [UpdatedDate] DATETIME NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'Title') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [Title] NVARCHAR(200) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'ConversationId') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [ConversationId] NVARCHAR(400) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'SourceSha256') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [SourceSha256] CHAR(64) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'ConversionEngine') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [ConversionEngine] NVARCHAR(50) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'ProcessingMs') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [ProcessingMs] INT NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'DownloadAllowed') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [DownloadAllowed] BIT NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'ClientIp') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [ClientIp] NVARCHAR(64) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'UserAgent') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [UserAgent] NVARCHAR(400) NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'ViewCount') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [ViewCount] INT NOT NULL CONSTRAINT [DF_FlipbookJobs_ViewCount] DEFAULT ((0));
IF COL_LENGTH(N'dbo.FlipbookJobs', N'LastViewedDate') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [LastViewedDate] DATETIME NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'ExpiresDate') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [ExpiresDate] DATETIME NULL;
IF COL_LENGTH(N'dbo.FlipbookJobs', N'DeletedDate') IS NULL
    ALTER TABLE dbo.[FlipbookJobs] ADD [DeletedDate] DATETIME NULL;
GO

/* -------------------------------------------------------------------------------------
   3. Foreign keys
   ------------------------------------------------------------------------------------- */
IF NOT EXISTS (SELECT 1 FROM sys.foreign_keys WHERE parent_object_id = OBJECT_ID(N'dbo.AccessAssignments') AND referenced_object_id = OBJECT_ID(N'dbo.AccessRoles'))
    ALTER TABLE dbo.[AccessAssignments] ADD CONSTRAINT [FK_AccessAssignments_AccessRoles] FOREIGN KEY ([RoleId]) REFERENCES dbo.[AccessRoles] ([RoleId]) ON DELETE CASCADE;
GO
IF NOT EXISTS (SELECT 1 FROM sys.foreign_keys WHERE parent_object_id = OBJECT_ID(N'dbo.AccessRolePermissions') AND referenced_object_id = OBJECT_ID(N'dbo.AccessRoles'))
    ALTER TABLE dbo.[AccessRolePermissions] ADD CONSTRAINT [FK_AccessRolePermissions_AccessRoles] FOREIGN KEY ([RoleId]) REFERENCES dbo.[AccessRoles] ([RoleId]) ON DELETE CASCADE;
GO

/* Check: every VIRA table should be listed */
SELECT t.name AS [Table], SUM(p.rows) AS [Rows]
FROM sys.tables t JOIN sys.partitions p ON p.object_id = t.object_id AND p.index_id IN (0, 1)
WHERE t.name IN (N'BotState', N'ActiveSessions', N'ChatLogs', N'UserFeedback', N'BotLogs', N'WebUserPreferences', N'WebChatMessages', N'AccessRoles', N'AccessRolePermissions', N'AccessAssignments', N'AccessGrants', N'AccessModules', N'AccessRequests', N'AccessRequestFiles', N'AccessRequestEvents', N'AccessAudit', N'AccessLog', N'AppFeedback', N'AppFeedbackEmails', N'KnowledgeSearchAudit', N'LDDocuments', N'LDCalculationAudit', N'PptDecks', N'FlipbookJobs')
GROUP BY t.name ORDER BY t.name;
GO
