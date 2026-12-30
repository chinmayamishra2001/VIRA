-- Adds the activity columns VIRA's flipbook feature (flipbook_module.py) logs to dbo.FlipbookJobs.
-- Safe to run more than once. All columns are nullable, so existing rows and the flipbook-backend are unaffected.
--
-- Status values written by VIRA:
--   Processing        file received, being converted
--   PasswordRequired  file is password-protected; waiting for the user's password
--   Completed         flipbook created (TotalPages, FlipbookPath, ViewerUrl set)
--   Rejected          not a supported file (image, Excel, renamed or damaged file, too large, too many pages)
--   Failed            conversion error, or too many incorrect passwords
--   Abandoned         password was never given before the request expired
-- Passwords are never stored.

IF COL_LENGTH('dbo.FlipbookJobs', 'UserName') IS NULL          ALTER TABLE dbo.FlipbookJobs ADD UserName NVARCHAR(200) NULL;
IF COL_LENGTH('dbo.FlipbookJobs', 'UserEmail') IS NULL         ALTER TABLE dbo.FlipbookJobs ADD UserEmail NVARCHAR(320) NULL;
IF COL_LENGTH('dbo.FlipbookJobs', 'UserObjectId') IS NULL      ALTER TABLE dbo.FlipbookJobs ADD UserObjectId NVARCHAR(100) NULL;
IF COL_LENGTH('dbo.FlipbookJobs', 'Channel') IS NULL           ALTER TABLE dbo.FlipbookJobs ADD Channel NVARCHAR(50) NULL;
IF COL_LENGTH('dbo.FlipbookJobs', 'FileType') IS NULL          ALTER TABLE dbo.FlipbookJobs ADD FileType NVARCHAR(20) NULL;
IF COL_LENGTH('dbo.FlipbookJobs', 'FileSizeBytes') IS NULL     ALTER TABLE dbo.FlipbookJobs ADD FileSizeBytes BIGINT NULL;
IF COL_LENGTH('dbo.FlipbookJobs', 'PasswordProtected') IS NULL ALTER TABLE dbo.FlipbookJobs ADD PasswordProtected BIT NULL;
IF COL_LENGTH('dbo.FlipbookJobs', 'PasswordAttempts') IS NULL  ALTER TABLE dbo.FlipbookJobs ADD PasswordAttempts INT NULL;
IF COL_LENGTH('dbo.FlipbookJobs', 'ViewerUrl') IS NULL         ALTER TABLE dbo.FlipbookJobs ADD ViewerUrl NVARCHAR(1000) NULL;
IF COL_LENGTH('dbo.FlipbookJobs', 'UpdatedDate') IS NULL       ALTER TABLE dbo.FlipbookJobs ADD UpdatedDate DATETIME NULL;

-- Added 2026-12-01: tracing, performance, audit and usage
IF COL_LENGTH('dbo.FlipbookJobs', 'Title') IS NULL             ALTER TABLE dbo.FlipbookJobs ADD Title NVARCHAR(200) NULL;            -- flipbook title shown to users
IF COL_LENGTH('dbo.FlipbookJobs', 'ConversationId') IS NULL    ALTER TABLE dbo.FlipbookJobs ADD ConversationId NVARCHAR(400) NULL;   -- Teams/Playground chat the request came from
IF COL_LENGTH('dbo.FlipbookJobs', 'SourceSha256') IS NULL      ALTER TABLE dbo.FlipbookJobs ADD SourceSha256 CHAR(64) NULL;          -- fingerprint of the uploaded file (spot duplicates)
IF COL_LENGTH('dbo.FlipbookJobs', 'ConversionEngine') IS NULL  ALTER TABLE dbo.FlipbookJobs ADD ConversionEngine NVARCHAR(50) NULL;  -- PyMuPDF, Microsoft Word, Microsoft PowerPoint, LibreOffice
IF COL_LENGTH('dbo.FlipbookJobs', 'ProcessingMs') IS NULL      ALTER TABLE dbo.FlipbookJobs ADD ProcessingMs INT NULL;               -- conversion + rendering time
IF COL_LENGTH('dbo.FlipbookJobs', 'DownloadAllowed') IS NULL   ALTER TABLE dbo.FlipbookJobs ADD DownloadAllowed BIT NULL;            -- viewer offers a PDF download (off for password-protected files)
IF COL_LENGTH('dbo.FlipbookJobs', 'ClientIp') IS NULL          ALTER TABLE dbo.FlipbookJobs ADD ClientIp NVARCHAR(64) NULL;          -- upload page only
IF COL_LENGTH('dbo.FlipbookJobs', 'UserAgent') IS NULL         ALTER TABLE dbo.FlipbookJobs ADD UserAgent NVARCHAR(400) NULL;        -- upload page only
IF COL_LENGTH('dbo.FlipbookJobs', 'ViewCount') IS NULL         ALTER TABLE dbo.FlipbookJobs ADD ViewCount INT NOT NULL CONSTRAINT DF_FlipbookJobs_ViewCount DEFAULT 0;
IF COL_LENGTH('dbo.FlipbookJobs', 'LastViewedDate') IS NULL    ALTER TABLE dbo.FlipbookJobs ADD LastViewedDate DATETIME NULL;
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'IX_FlipbookJobs_User_Created' AND object_id = OBJECT_ID('dbo.FlipbookJobs'))
    CREATE INDEX IX_FlipbookJobs_User_Created ON dbo.FlipbookJobs (UserObjectId, CreatedDate DESC) INCLUDE (Status, CompletedDate, TotalPages);

-- Added 2026-12-01: retention (FLIPBOOK_RETENTION_DAYS, default 7) and user deletion.
-- New statuses: Expired (removed by the retention clean-up), Deleted (removed by its owner).
IF COL_LENGTH('dbo.FlipbookJobs', 'ExpiresDate') IS NULL       ALTER TABLE dbo.FlipbookJobs ADD ExpiresDate DATETIME NULL;
IF COL_LENGTH('dbo.FlipbookJobs', 'DeletedDate') IS NULL       ALTER TABLE dbo.FlipbookJobs ADD DeletedDate DATETIME NULL;
