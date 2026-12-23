CREATE TABLE "Users" ("Id" uuid PRIMARY KEY DEFAULT gen_random_uuid(), "Name" text NOT NULL, "Email" text NOT NULL, "Phone" text, "InternalNote" text);
CREATE TABLE "Rooms" ("Id" uuid PRIMARY KEY DEFAULT gen_random_uuid(), "Number" text NOT NULL, "Type" text NOT NULL);
CREATE TABLE "Bookings" ("Id" uuid PRIMARY KEY DEFAULT gen_random_uuid(), "UserId" uuid NOT NULL REFERENCES "Users"("Id"), "RoomId" uuid NOT NULL REFERENCES "Rooms"("Id"), "CheckIn" date NOT NULL, "Total" numeric(10,2) NOT NULL, "Status" text NOT NULL);
COMMENT ON TABLE "Bookings" IS 'One row per reservation.';
COMMENT ON COLUMN "Bookings"."Total" IS 'Gross amount in USD before refunds.';
INSERT INTO "Users" ("Name","Email","Phone","InternalNote") VALUES ('Ana','ana@example.com','555-0101','vip'),('Bo','bo@example.com','555-0102',NULL),('Cy','cy@example.com',NULL,'late payer');
INSERT INTO "Rooms" ("Number","Type") VALUES ('101','single'),('102','double');
INSERT INTO "Bookings" ("UserId","RoomId","CheckIn","Total","Status")
  SELECT u."Id", r."Id", DATE '2026-12-01' + (row_number() over ())::int, 100 + 25*(row_number() over ()), CASE WHEN row_number() over () % 3 = 0 THEN 'Cancelled' ELSE 'Paid' END   -- deterministic: every run has both statuses
  FROM "Users" u CROSS JOIN "Rooms" r;
-- roles: a read-only reader for the gateway, a narrow analyst, and a read-only login for the engine (it keeps its own
-- state in a local file and must never need to create anything in this database)
CREATE ROLE opspilot_reader LOGIN PASSWORD 'readerpw';
GRANT CONNECT ON DATABASE hotel TO opspilot_reader;
GRANT USAGE ON SCHEMA public TO opspilot_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO opspilot_reader;
CREATE ROLE analyst_ro NOLOGIN;
GRANT USAGE ON SCHEMA public TO analyst_ro;
GRANT SELECT ON "Bookings", "Rooms" TO analyst_ro;
GRANT analyst_ro TO opspilot_reader;
CREATE ROLE opspilot_engine LOGIN PASSWORD 'enginepw';
GRANT CONNECT ON DATABASE hotel TO opspilot_engine;
GRANT USAGE ON SCHEMA public TO opspilot_engine;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO opspilot_engine;
