import fs from "node:fs";

const configPath = process.env.INTEGRATION_RESIDENT_CONFIG ?? "<DATA_ROOT>";
const apply = process.argv.includes("--apply");
const source = JSON.parse(fs.readFileSync(configPath, "utf8").replace(/^\uFEFF/, ""));
const config = source.plugins?.entries?.["resident-profiles"]?.config;
if (!config) throw new Error("resident-profiles plugin config is missing");

const activationAt = new Date().toISOString();
const preview = { configPath, apply, activationAt, effect: "Only sessions created at or after this timestamp become eligible for the nightly Weaver. Earlier sessions remain permanently excluded." };
if (!apply) {
  process.stdout.write(`${JSON.stringify({ ...preview, status: "preview" })}\n`);
  process.exit(0);
}

const stamp = activationAt.replace(/[:.]/g, "-");
const backupPath = `${configPath}.before-session-weaver-activation-${stamp}.json`;
if (!fs.existsSync(backupPath)) fs.copyFileSync(configPath, backupPath);
config.sessionWeaver = { enabled: true, activatedAt: activationAt };
const temporary = `${configPath}.${process.pid}.tmp`;
fs.writeFileSync(temporary, `${JSON.stringify(source, null, 2)}\n`, "utf8");
fs.renameSync(temporary, configPath);
process.stdout.write(`${JSON.stringify({ ...preview, status: "activated", backupPath })}\n`);
