-- The same hotel as hotel.sql, for MySQL 8. Applied as root to a fresh server:
--   docker run -d --name opspilot-m5-mysql -e MYSQL_ROOT_PASSWORD=rootpw -p 53306:3306 mysql:8.4
--   docker exec -i opspilot-m5-mysql mysql -uroot -prootpw < scripts/e2e/hotel_mysql.sql
CREATE DATABASE IF NOT EXISTS hotel CHARACTER SET utf8mb4;
USE hotel;
CREATE TABLE `Users` (`Id` CHAR(36) PRIMARY KEY DEFAULT (UUID()), `Name` VARCHAR(100) NOT NULL, `Email` VARCHAR(200) NOT NULL, `Phone` VARCHAR(50), `InternalNote` VARCHAR(200));
CREATE TABLE `Rooms` (`Id` CHAR(36) PRIMARY KEY DEFAULT (UUID()), `Number` VARCHAR(20) NOT NULL, `Type` VARCHAR(20) NOT NULL);
CREATE TABLE `Bookings` (
  `Id` CHAR(36) PRIMARY KEY DEFAULT (UUID()),
  `UserId` CHAR(36) NOT NULL, `RoomId` CHAR(36) NOT NULL,
  `CheckIn` DATE NOT NULL,
  `Total` DECIMAL(10,2) NOT NULL COMMENT 'Gross amount in USD before refunds.',
  `Status` VARCHAR(20) NOT NULL,
  FOREIGN KEY (`UserId`) REFERENCES `Users`(`Id`), FOREIGN KEY (`RoomId`) REFERENCES `Rooms`(`Id`)
) COMMENT = 'One row per reservation.';
INSERT INTO `Users` (`Name`,`Email`,`Phone`,`InternalNote`) VALUES ('Ana','ana@example.com','555-0101','vip'),('Bo','bo@example.com','555-0102',NULL),('Cy','cy@example.com',NULL,'late payer');
INSERT INTO `Rooms` (`Number`,`Type`) VALUES ('101','single'),('102','double');
-- deterministic: every run has both statuses
INSERT INTO `Bookings` (`UserId`,`RoomId`,`CheckIn`,`Total`,`Status`)
  SELECT x.uid, x.rid, DATE '2026-12-01' + INTERVAL x.n DAY, 100 + 25 * x.n, IF(x.n % 3 = 0, 'Cancelled', 'Paid')
  FROM (SELECT u.`Id` AS uid, r.`Id` AS rid, ROW_NUMBER() OVER () AS n FROM `Users` u CROSS JOIN `Rooms` r) x;
-- logins: a read-only reader for the gateway, a read-only login for the engine, and an administrator-like one that the
-- privilege check must flag
CREATE USER 'opspilot_reader'@'%' IDENTIFIED BY 'readerpw';
GRANT SELECT ON hotel.* TO 'opspilot_reader'@'%';
CREATE USER 'opspilot_engine'@'%' IDENTIFIED BY 'enginepw';
GRANT SELECT ON hotel.* TO 'opspilot_engine'@'%';
CREATE USER 'opspilot_admin'@'%' IDENTIFIED BY 'adminpw';
GRANT ALL PRIVILEGES ON hotel.* TO 'opspilot_admin'@'%';
GRANT FILE ON *.* TO 'opspilot_admin'@'%';
