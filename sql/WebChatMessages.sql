-- Chat history of the VIRA web app (/app), written by webchat_module.py.
-- VIRA creates this table itself at start-up if it is missing; this script is for creating it by hand.
-- One row per message: FromUser = 1 for the user's messages, 0 for VIRA's. ActivityJson is the full message
-- (text, cards, attachments) as shown in the browser. UpdatedDate is set when VIRA updates a card.

IF OBJECT_ID('dbo.WebChatMessages') IS NULL
BEGIN
    CREATE TABLE dbo.WebChatMessages (
        Id BIGINT IDENTITY(1,1) PRIMARY KEY,
        ConversationId NVARCHAR(200) NOT NULL,
        UserObjectId NVARCHAR(100) NOT NULL,
        ActivityId NVARCHAR(100) NOT NULL,
        FromUser BIT NOT NULL,
        ActivityJson NVARCHAR(MAX) NOT NULL,
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_WebChatMessages_Created DEFAULT GETDATE(),
        UpdatedDate DATETIME NULL);
    CREATE INDEX IX_WebChatMessages_User ON dbo.WebChatMessages (UserObjectId, ConversationId, Id);
    CREATE INDEX IX_WebChatMessages_Activity ON dbo.WebChatMessages (ConversationId, ActivityId);
END
