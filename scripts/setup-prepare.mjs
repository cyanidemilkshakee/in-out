// Prepare a local install: install locked Node dependencies, create .env when
// missing, prompt once for optional SMTP, fill secrets, and sync URLs.
import { randomBytes } from "node:crypto";
import { constants } from "node:fs";
import { open, readFile, rename, rm, writeFile } from "node:fs/promises";
import { spawnSync } from "node:child_process";
import { emitKeypressEvents } from "node:readline";
import { createInterface } from "node:readline/promises";
import { stdin, stdout } from "node:process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const repositoryRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const exampleFile = path.join(repositoryRoot, ".env.example");
const environmentFile = path.join(repositoryRoot, ".env");
const featureSecrets = {
  database: ["POSTGRES_PASSWORD", "APP_DB_PASSWORD", "MIGRATION_DB_PASSWORD", "KEYCLOAK_DB_PASSWORD", "TEMPORAL_DB_PASSWORD"],
  redis: ["REDIS_QUOTA_PASSWORD", "REDIS_EVENTS_PASSWORD", "REDIS_GATEWAY_PASSWORD"],
  gateway: ["KONG_IDENTITY_SECRET", "KONG_TERMINAL_SECRET"],
  auth: ["AUTH_SECRET"],
  keycloak: ["KEYCLOAK_CLIENT_SECRET", "KEYCLOAK_BOOTSTRAP_ADMIN_PASSWORD", "KEYCLOAK_PASSWORD_UPDATE_CLIENT_SECRET"],
  "keycloak-admin": ["KEYCLOAK_ADMIN_SERVICE_CLIENT_SECRET"],
};
const setupSecrets = ["KEYCLOAK_INVITE_CLIENT_SECRET"];

async function initializeEnvironmentFile() {
  let created = false;
  try {
    await writeFile(environmentFile, await readFile(exampleFile), { flag: "wx", mode: 0o600 });
    created = true;
    console.log("Created .env from .env.example.");
  } catch (error) {
    if (error.code !== "EEXIST") throw error;
  }
  const file = await open(environmentFile, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0));
  try {
    const info = await file.stat();
    if (!info.isFile()) throw new Error(".env must be a regular file.");
    if (process.platform !== "win32" && (info.mode & 0o777) !== 0o600) await file.chmod(0o600);
  } finally {
    await file.close();
  }
  return created;
}

function readEnvValue(source, key) {
  const line = source.split(/\r?\n/).find(item => item.startsWith(key + "="));
  if (!line) return "";
  let value = line.slice(key.length + 1).trim();
  if (value.length >= 2 && value.startsWith("'") && value.endsWith("'")) {
    return value.slice(1, -1).replace(/\\'/g, "'");
  }
  if (value.length >= 2 && value.startsWith('"') && value.endsWith('"')) {
    try {
      return JSON.parse(value);
    } catch {
      return value.slice(1, -1);
    }
  }
  return value.replace(/\s+#.*$/, "").trim();
}

function envValue(value) {
  return value ? "'" + value.replace(/'/g, "\\'") + "'" : "";
}

async function writeEnvironmentValues(values) {
  const source = await readFile(environmentFile, "utf8");
  const newline = source.includes("\r\n") ? "\r\n" : "\n";
  let result = source;
  const missing = [];
  for (const [key, value] of Object.entries(values)) {
    const line = key + "=" + envValue(value);
    const pattern = new RegExp("^" + key + "=[^\\r\\n]*", "m");
    if (pattern.test(result)) result = result.replace(pattern, line);
    else missing.push(line);
  }
  if (missing.length) {
    if (result && !result.endsWith("\n")) result += newline;
    result += missing.join(newline) + newline;
  }
  const temporaryFile = path.join(repositoryRoot, ".env." + randomBytes(16).toString("hex") + ".tmp");
  try {
    await writeFile(temporaryFile, result, { flag: "wx", mode: 0o600 });
    await rename(temporaryFile, environmentFile);
  } finally {
    await rm(temporaryFile, { force: true });
  }
}

async function promptSecret(label) {
  const input = stdin;
  if (!input.isTTY || typeof input.setRawMode !== "function") {
    throw new Error("SMTP password entry requires an interactive terminal.");
  }
  const wasRaw = input.isRaw;
  emitKeypressEvents(input);
  input.setRawMode(true);
  input.resume();
  stdout.write(label);
  return new Promise((resolve, reject) => {
    let value = "";
    const finish = (error) => {
      input.off("keypress", onKeypress);
      input.setRawMode(wasRaw);
      input.pause();
      stdout.write("\n");
      if (error) reject(error);
      else resolve(value);
    };
    const onKeypress = (character, key = {}) => {
      if (key.ctrl && key.name === "c") {
        finish(new Error("SMTP setup cancelled."));
        return;
      }
      if (key.name === "return" || key.name === "enter") {
        finish();
        return;
      }
      if (key.name === "backspace") {
        const chars = Array.from(value);
        if (chars.length) {
          chars.pop();
          value = chars.join("");
          stdout.write("\b \b");
        }
        return;
      }
      if (character && !key.ctrl && !key.meta && character >= " ") {
        value += character;
        stdout.write("*");
      }
    };
    input.on("keypress", onKeypress);
  });
}

async function configureSmtpInteractively() {
  if (!stdin.isTTY || !stdout.isTTY) {
    console.log("Skipping optional SMTP prompts because no interactive terminal is available.");
    return;
  }

  const source = await readFile(environmentFile, "utf8");
  const current = Object.fromEntries([
    "KEYCLOAK_SMTP_HOST",
    "KEYCLOAK_SMTP_PORT",
    "KEYCLOAK_SMTP_FROM",
    "KEYCLOAK_SMTP_FROM_DISPLAY_NAME",
    "KEYCLOAK_SMTP_AUTH",
    "KEYCLOAK_SMTP_USER",
    "KEYCLOAK_SMTP_PASSWORD",
    "KEYCLOAK_SMTP_STARTTLS",
    "KEYCLOAK_SMTP_SSL",
  ].map(key => [key, readEnvValue(source, key)]));
  const existingConfigured = Boolean(current.KEYCLOAK_SMTP_HOST && current.KEYCLOAK_SMTP_FROM);
  const rl = createInterface({ input: stdin, output: stdout, crlfDelay: Infinity });
  const answer = await rl.question(existingConfigured
    ? "SMTP settings already exist. Update them now? [y/N] "
    : "Configure optional SMTP for invitation and recovery email now? [y/N] ");
  if (!/^y(es)?$/i.test(answer.trim())) {
    rl.close();
    console.log("Keeping current SMTP settings.");
    return;
  }

  const ask = async (label, value, fallback = "") => {
    const defaultValue = value || fallback;
    const hint = defaultValue ? " [" + defaultValue + "]" : "";
    return (await rl.question(label + hint + ": ")).trim() || defaultValue;
  };
  const askRequired = async (label, value, fallback = "") => {
    let result = await ask(label, value, fallback);
    while (!result) {
      console.log(label + " is required.");
      result = await ask(label, value, fallback);
    }
    return result;
  };
  const askYesNo = async (label, defaultValue) => {
    while (true) {
      const answer = (await rl.question(label + (defaultValue ? " [Y/n] " : " [y/N] "))).trim().toLowerCase();
      if (!answer) return defaultValue;
      if (["y", "yes"].includes(answer)) return true;
      if (["n", "no"].includes(answer)) return false;
      console.log("Enter yes or no.");
    }
  };

  let host;
  let port;
  let from;
  let fromDisplayName;
  let auth;
  let username;
  let security;
  try {
    console.log("\nSMTP password input is hidden. Press Enter to keep an existing password.");
    host = await askRequired("SMTP server host", current.KEYCLOAK_SMTP_HOST);
    port = await ask("SMTP port", current.KEYCLOAK_SMTP_PORT, "587");
    while (!/^\d+$/.test(port) || Number(port) < 1 || Number(port) > 65535) {
      console.log("SMTP port must be an integer from 1 to 65535.");
      port = await ask("SMTP port", current.KEYCLOAK_SMTP_PORT, "587");
    }
    from = await askRequired("Permitted sender email address", current.KEYCLOAK_SMTP_FROM);
    fromDisplayName = await ask("Sender display name", current.KEYCLOAK_SMTP_FROM_DISPLAY_NAME, "InOut Management");
    auth = await askYesNo("Does your SMTP provider require authentication?", current.KEYCLOAK_SMTP_AUTH.toLowerCase() !== "false");
    username = auth ? await askRequired("SMTP username", current.KEYCLOAK_SMTP_USER) : "";

    const currentSecurity = current.KEYCLOAK_SMTP_SSL.toLowerCase() === "true"
      ? "ssl"
      : current.KEYCLOAK_SMTP_STARTTLS.toLowerCase() === "false" ? "none" : "starttls";
    security = await ask("SMTP encryption (starttls, ssl, or none)", currentSecurity);
    while (!["starttls", "ssl", "none"].includes(security.toLowerCase())) {
      console.log("Choose starttls, ssl, or none.");
      security = await ask("SMTP encryption (starttls, ssl, or none)", currentSecurity);
    }
  } finally {
    rl.close();
  }

  let password = auth ? current.KEYCLOAK_SMTP_PASSWORD : "";
  if (auth) {
    const entered = await promptSecret("SMTP password (hidden; Enter keeps the existing value): ");
    if (entered) password = entered;
    while (!password) {
      console.log("A password is required when SMTP authentication is enabled.");
      password = await promptSecret("SMTP password (hidden): ");
    }
  }
  const mode = security.toLowerCase();
  await writeEnvironmentValues({
    KEYCLOAK_SMTP_HOST: host,
    KEYCLOAK_SMTP_PORT: port,
    KEYCLOAK_SMTP_FROM: from,
    KEYCLOAK_SMTP_FROM_DISPLAY_NAME: fromDisplayName,
    KEYCLOAK_SMTP_AUTH: String(auth),
    KEYCLOAK_SMTP_USER: username,
    KEYCLOAK_SMTP_PASSWORD: password,
    KEYCLOAK_SMTP_STARTTLS: String(mode === "starttls"),
    KEYCLOAK_SMTP_SSL: String(mode === "ssl"),
  });
  console.log("SMTP settings saved to .env. Secret values are not printed.");
}

function installLockedDependencies() {
  const npmCli = process.env.npm_execpath;
  if (!npmCli) throw new Error("Run this through npm: npm run setup:prepare");
  console.log("\n> npm ci");
  const result = spawnSync(process.execPath, [npmCli, "ci"], {
    cwd: repositoryRoot,
    env: process.env,
    stdio: "inherit",
    windowsHide: true,
  });
  if (result.error) throw new Error(`Could not run npm ci: ${result.error.message}`);
  if (result.status !== 0) process.exit(result.status ?? 1);
}

function readArguments() {
  const args = process.argv.slice(2);
  if (args.length === 1 && args[0] === "--prepare") return { prepare: true, initOnly: false, urlsOnly: false, feature: "all" };
  if (args.length === 1 && args[0] === "--init-only") return { prepare: false, initOnly: true, urlsOnly: false, feature: "all" };
  if (args.length === 1 && args[0] === "--urls-only") return { prepare: false, initOnly: false, urlsOnly: true, feature: "all" };
  if (args.length === 0) return { prepare: false, initOnly: false, urlsOnly: false, feature: "all" };

  const selected = args.length === 1 ? args[0] : args[0] === "--feature" ? args[1] : undefined;
  if ((args.length !== 1 && args.length !== 2) ||
      (args.length === 2 && args[0] !== "--feature") ||
      (selected !== "all" && !Object.hasOwn(featureSecrets, selected))) {
    const availableFeatures = [...Object.keys(featureSecrets), "all"].join("|");
    throw new Error(
      "Usage: npm run setup:prepare | npm run env:init | " +
      "npm run env:urls:sync | npm run env:secrets:generate -- [--feature " + availableFeatures + "]",
    );
  }
  return { prepare: false, initOnly: false, urlsOnly: false, feature: selected };
}

function configuredPort(source, key, fallback) {
  const match = source.match(new RegExp(`^${key}=([^\\r\\n]*)\\r?$`, "m"));
  const value = match?.[1].trim();
  if (!value) return fallback;
  if (!/^\d+$/.test(value) || Number(value) < 1 || Number(value) > 65535) {
    throw new Error(`${key} must be an integer from 1 to 65535`);
  }
  return String(Number(value));
}

function canSyncLocalUrl(key, value) {
  if (!value.trim()) return true;
  const managedLocalUrls = {
    AUTH_URL: ["app.localhost", "/"],
    INOUT_APP_URL: ["app.localhost", "/"],
    PYTHON_API_URL: ["127.0.0.1", "/"],
    KEYCLOAK_PUBLIC_URL: ["auth.localhost", "/"],
  };
  try {
    const url = new URL(value);
    const [hostname, pathname] = managedLocalUrls[key];
    return url.protocol === "http:" && url.hostname === hostname &&
      url.pathname === pathname && !url.search && !url.hash;
  } catch {
    return false;
  }
}

async function generateMissingSecretsAndSyncUrls({ feature, urlsOnly }) {
  const source = await readFile(environmentFile, "utf8");
  const urls = feature === "all" ? {
    AUTH_URL: `http://app.localhost:${configuredPort(source, "APP_PORT", "1008")}`,
    INOUT_APP_URL: `http://app.localhost:${configuredPort(source, "APP_PORT", "1008")}`,
    PYTHON_API_URL: `http://127.0.0.1:${configuredPort(source, "PYTHON_API_PORT", "1002")}`,
    KEYCLOAK_PUBLIC_URL: `http://auth.localhost:${configuredPort(source, "KEYCLOAK_PORT", "1005")}`,
  } : {};
  const secrets = new Set(urlsOnly ? [] : feature === "all"
    ? [...Object.values(featureSecrets).flat(), ...setupSecrets]
    : featureSecrets[feature]);
  let filled = 0;
  const filledKeys = [];
  const foundKeys = new Set();
  const foundUrlKeys = new Set();
  const updatedUrlKeys = [];

  let result = source.replace(/^([A-Z][A-Z0-9_]*)=([^\r\n]*)/gm, (line, key, value) => {
    if (secrets.has(key)) {
      foundKeys.add(key);
      if (value.trim()) return line;
      filled++;
      filledKeys.push(key);
      return `${key}=${randomBytes(32).toString("base64url")}`;
    }
    if (!Object.hasOwn(urls, key)) return line;
    foundUrlKeys.add(key);
    if (!canSyncLocalUrl(key, value) || value.trim() === urls[key]) return line;
    updatedUrlKeys.push(key);
    return `${key}=${urls[key]}`;
  });

  const missingKeys = [...secrets].filter(key => !foundKeys.has(key));
  const missingUrlKeys = Object.keys(urls).filter(key => !foundUrlKeys.has(key));
  if (missingKeys.length || missingUrlKeys.length) {
    const newline = source.includes("\r\n") ? "\r\n" : "\n";
    if (result && !result.endsWith("\n")) result += newline;
    result += [
      ...missingKeys.map(key => `${key}=${randomBytes(32).toString("base64url")}`),
      ...missingUrlKeys.map(key => `${key}=${urls[key]}`),
    ].join(newline);
    filled += missingKeys.length;
    filledKeys.push(...missingKeys);
  }

  if (filled || updatedUrlKeys.length || missingUrlKeys.length) {
    const temporaryFile = path.join(repositoryRoot, `.env.${randomBytes(16).toString("hex")}.tmp`);
    try {
      await writeFile(temporaryFile, result, { flag: "wx", mode: 0o600 });
      await rename(temporaryFile, environmentFile);
    } finally {
      await rm(temporaryFile, { force: true });
    }
  }
  console.log(`Filled ${filled} empty secret field(s) for ${feature}: ${filledKeys.join(", ") || "none"}. Secret values are not printed.`);
  if (feature === "all") {
    console.log(`Synchronized ${updatedUrlKeys.length + missingUrlKeys.length} local URL field(s) with configured ports: ${[...updatedUrlKeys, ...missingUrlKeys].join(", ") || "none"}.`);
  }
  if (feature === "all" && !urlsOnly) {
    console.log("Use --feature to scope generation. For an existing installation, do not fill blank database or Keycloak bootstrap secrets unless you have confirmed they match the persisted services.");
  }
  console.log("Provider-issued credentials (such as SMTP passwords) are never generated by this script.");
}

async function main() {
  const options = readArguments();
  if (options.prepare) installLockedDependencies();
  const environmentFileCreated = await initializeEnvironmentFile();
  if (environmentFileCreated && (options.prepare || options.initOnly)) await configureSmtpInteractively();
  if (options.initOnly) return;
  await generateMissingSecretsAndSyncUrls(options);
}

main().catch(error => {
  console.error(error instanceof Error ? error.message : String(error));
  process.exitCode = 1;
});
