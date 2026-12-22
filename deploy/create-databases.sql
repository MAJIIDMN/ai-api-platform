-- One database per service, so no service can read another's tables. `limits` is the shared one.
CREATE DATABASE identity;
CREATE DATABASE inference;
CREATE DATABASE jobs;
CREATE DATABASE metering;
CREATE DATABASE limits;
