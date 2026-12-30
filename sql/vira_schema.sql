/* =====================================================================================
   VIRA: database schema (SQL Server)
   Creates every table the VIRA project uses, with their keys, defaults and indexes.
   Generated on 04 Dec 2026 from the live VIRA_Test database.

   Safe to run more than once: each table is created only if it doesn't exist yet.
   It does not change tables that already exist (VIRA itself adds any missing
   columns when it starts).

   Usage:  run in SSMS / Azure Data Studio against an empty database, e.g.
           CREATE DATABASE VIRA;  then  USE VIRA;  then run this script.
   ===================================================================================== */
SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

/* -------------------------------------------------------------------------------------
   Bot core (Teams bot state, sessions, chat logs, feedback)  -- mssql_storage.py, db_logger.py
   ------------------------------------------------------------------------------------- */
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

/* -------------------------------------------------------------------------------------
   Web app chat  -- webchat_module.py
   ------------------------------------------------------------------------------------- */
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

/* -------------------------------------------------------------------------------------
   Roles, permissions and access requests  -- access_module.py, access_evidence.py, access_mail.py, access_manager.py
   ------------------------------------------------------------------------------------- */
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

/* -------------------------------------------------------------------------------------
   Rate VIRA Web: app feedback  -- app_feedback.py, feedback_mail.py
   ------------------------------------------------------------------------------------- */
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

/* -------------------------------------------------------------------------------------
   Knowledge search  -- knowledge.py
   ------------------------------------------------------------------------------------- */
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

/* -------------------------------------------------------------------------------------
   LD calculator  -- ld_module.py
   ------------------------------------------------------------------------------------- */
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

/* -------------------------------------------------------------------------------------
   Presentations  -- ppt_module.py
   ------------------------------------------------------------------------------------- */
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

/* -------------------------------------------------------------------------------------
   Flipbooks  -- flipbook_module.py (table also defined in flipbook-backend/sql/Create_FlipbookJobs.sql)
   ------------------------------------------------------------------------------------- */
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
   Foreign keys
   ------------------------------------------------------------------------------------- */
IF NOT EXISTS (SELECT 1 FROM sys.foreign_keys WHERE parent_object_id = OBJECT_ID(N'dbo.AccessAssignments') AND referenced_object_id = OBJECT_ID(N'dbo.AccessRoles'))
    ALTER TABLE dbo.[AccessAssignments] ADD CONSTRAINT [FK_AccessAssignments_AccessRoles] FOREIGN KEY ([RoleId]) REFERENCES dbo.[AccessRoles] ([RoleId]) ON DELETE CASCADE;
GO
IF NOT EXISTS (SELECT 1 FROM sys.foreign_keys WHERE parent_object_id = OBJECT_ID(N'dbo.AccessRolePermissions') AND referenced_object_id = OBJECT_ID(N'dbo.AccessRoles'))
    ALTER TABLE dbo.[AccessRolePermissions] ADD CONSTRAINT [FK_AccessRolePermissions_AccessRoles] FOREIGN KEY ([RoleId]) REFERENCES dbo.[AccessRoles] ([RoleId]) ON DELETE CASCADE;
GO
