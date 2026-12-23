-- The same hotel as hotel.sql, for SQL Server 2022. Applied as sa to a fresh server:
--   docker run -d --name opspilot-m5-mssql -e ACCEPT_EULA=Y -e MSSQL_SA_PASSWORD='Sa-pw-0123456' -p 51433:1433 mcr.microsoft.com/mssql/server:2022-latest
--   docker exec -i opspilot-m5-mssql /opt/mssql-tools18/bin/sqlcmd -C -S localhost -U sa -P 'Sa-pw-0123456' -b < scripts/e2e/hotel_mssql.sql
CREATE DATABASE hotel;
GO
USE hotel;
GO
CREATE TABLE dbo.Users (Id UNIQUEIDENTIFIER NOT NULL PRIMARY KEY DEFAULT NEWID(), Name NVARCHAR(100) NOT NULL, Email NVARCHAR(200) NOT NULL, Phone NVARCHAR(50) NULL, InternalNote NVARCHAR(200) NULL);
CREATE TABLE dbo.Rooms (Id UNIQUEIDENTIFIER NOT NULL PRIMARY KEY DEFAULT NEWID(), Number NVARCHAR(20) NOT NULL, Type NVARCHAR(20) NOT NULL);
CREATE TABLE dbo.Bookings (
  Id UNIQUEIDENTIFIER NOT NULL PRIMARY KEY DEFAULT NEWID(),
  UserId UNIQUEIDENTIFIER NOT NULL REFERENCES dbo.Users(Id),
  RoomId UNIQUEIDENTIFIER NOT NULL REFERENCES dbo.Rooms(Id),
  CheckIn DATE NOT NULL, Total DECIMAL(10,2) NOT NULL, Status NVARCHAR(20) NOT NULL);
EXEC sys.sp_addextendedproperty @name = N'MS_Description', @value = N'One row per reservation.', @level0type = N'SCHEMA', @level0name = N'dbo', @level1type = N'TABLE', @level1name = N'Bookings';
EXEC sys.sp_addextendedproperty @name = N'MS_Description', @value = N'Gross amount in USD before refunds.', @level0type = N'SCHEMA', @level0name = N'dbo', @level1type = N'TABLE', @level1name = N'Bookings', @level2type = N'COLUMN', @level2name = N'Total';
INSERT INTO dbo.Users (Name, Email, Phone, InternalNote) VALUES ('Ana','ana@example.com','555-0101','vip'),('Bo','bo@example.com','555-0102',NULL),('Cy','cy@example.com',NULL,'late payer');
INSERT INTO dbo.Rooms (Number, Type) VALUES ('101','single'),('102','double');
-- deterministic: every run has both statuses
INSERT INTO dbo.Bookings (UserId, RoomId, CheckIn, Total, Status)
  SELECT x.uid, x.rid, DATEADD(day, x.n, '2026-12-01'), 100 + 25 * x.n, CASE WHEN x.n % 3 = 0 THEN 'Cancelled' ELSE 'Paid' END
  FROM (SELECT u.Id AS uid, r.Id AS rid, ROW_NUMBER() OVER (ORDER BY u.Id, r.Id) AS n FROM dbo.Users u CROSS JOIN dbo.Rooms r) x;
GO
-- logins: a read-only reader for the gateway, a read-only login for the engine, and an owner that the privilege check must flag
USE master;
CREATE LOGIN opspilot_reader WITH PASSWORD = 'Reader-pw-0123', CHECK_POLICY = OFF;
CREATE LOGIN opspilot_engine WITH PASSWORD = 'Engine-pw-0123', CHECK_POLICY = OFF;
CREATE LOGIN opspilot_admin  WITH PASSWORD = 'Admin-pw-0123',  CHECK_POLICY = OFF;
CREATE LOGIN opspilot_noplan WITH PASSWORD = 'Noplan-pw-0123', CHECK_POLICY = OFF;  -- a reader without SHOWPLAN
GO
USE hotel;
CREATE USER opspilot_reader FOR LOGIN opspilot_reader; ALTER ROLE db_datareader ADD MEMBER opspilot_reader;
CREATE USER opspilot_engine FOR LOGIN opspilot_engine; ALTER ROLE db_datareader ADD MEMBER opspilot_engine;
-- SHOWPLAN lets a login ask for a query plan (estimates only); it does not allow reading or writing any data
GRANT SHOWPLAN TO opspilot_reader; GRANT SHOWPLAN TO opspilot_engine;
CREATE USER opspilot_admin  FOR LOGIN opspilot_admin;  ALTER ROLE db_owner ADD MEMBER opspilot_admin;
CREATE USER opspilot_noplan FOR LOGIN opspilot_noplan; ALTER ROLE db_datareader ADD MEMBER opspilot_noplan;
GO
