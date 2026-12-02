import { randomBytes } from "node:crypto";
import { constants } from "node:fs";
import { open, rename, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:net";
import { stdin, stdout } from "node:process";
import { createInterface } from "node:readline/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const repositoryRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const environmentFile = path.join(repositoryRoot, ".env");

const ports = [
  { key: "APP_PORT", flag: "--app", label: "Browser app", default: "1008" },
  { key: "PYTHON_API_PORT", flag: "--api", label: "API", default: "1002" },
  { key: "KEYCLOAK_PORT", flag: "--keycloak", label: "Public Keycloak", default: "1005" },
  { key: "KEYCLOAK_ADMIN_PORT", flag: "--keycloak-admin", label: "Keycloak admin", default: "1009" },
  { key: "TERMINAL_TLS_PORT", flag: "--terminal-tls", label: "Terminal mTLS", default: "1011" },
  { key: "TEMPORAL_UI_HOST_PORT", flag: "--temporal-ui", label: "Temporal UI", default: "1007" },
  { key: "PROMETHEUS_PORT", flag: "--prometheus", label: "Prometheus", default: "1010" },
];

const portByFlag = new Map(ports.map(port => [port.flag, port]));
const managedUrls = [
  { key: "AUTH_URL", portKey: "APP_PORT", hostname: "app.localhost", pathname: "/" },
  { key: "INOUT_APP_URL", portKey: "APP_PORT", hostname: "app.localhost", pathname: "/" },
  { key: "PYTHON_API_URL", portKey: "PYTHON_API_PORT", hostname: "127.0.0.1", pathname: "/" },
  { key: "KEYCLOAK_PUBLIC_URL", portKey: "KEYCLOAK_PORT", hostname: "auth.localhost", pathname: "/" },
  { key: "KEYCLOAK_ADMIN_CONSOLE_URL", portKey: "KEYCLOAK_ADMIN_PORT", hostname: "auth.localhost", pathname: "/admin/master/console/" },
];

function readValue(raw) {
  let value = raw.trim();
  const singleQuoted = value.match(/^'((?:\\'|[^'])*)'(?:\s+#.*)?$/);
  if (singleQuoted) return singleQuoted[1].replace(/\\'/g, "'");
  const doubleQuoted = value.match(/^((?:"(?:\\.|[^"\\])*"))(?:\s+#.*)?$/);
  if (doubleQuoted) {
    try {
      return JSON.parse(doubleQuoted[1]);
    } catch {
      return doubleQuoted[1].slice(1, -1);
    }
  }
  return value.replace(/\s+#.*$/, "").trim();
}

function readManagedValues(source) {
  const keys = new Set([...ports.map(port => port.key), ...managedUrls.map(url => url.key)]);
  const values = new Map();
  for (const line of source.split(/\r?\n/)) {
    const match = line.match(/^\s*([A-Z][A-Z0-9_]*)\s*=(.*)$/);
    if (!match || !keys.has(match[1])) continue;
    if (values.has(match[1])) throw new Error(`.env contains more than one ${match[1]} assignment.`);
    values.set(match[1], readValue(match[2]));
  }
  return values;
}

function parsePort(value, key) {
  if (!/^\d+$/.test(value)) throw new Error(`${key} must be an integer from 1 to 65535.`);
  const numeric = Number(value);
  if (!Number.isSafeInteger(numeric) || numeric < 1 || numeric > 65535) {
    throw new Error(`${key} must be an integer from 1 to 65535.`);
  }
  return String(numeric);
}

function currentPorts(envValues) {
  return new Map(ports.map(port => [
    port.key,
    parsePort(envValues.get(port.key) || port.default, port.key),
  ]));
}

function parseArguments(args) {
  const requested = new Map();
  let yes = false;
  let help = false;

  for (let index = 0; index < args.length; index++) {
    const argument = args[index];
    if (argument === "--help" || argument === "-h") {
      help = true;
      continue;
    }
    if (argument === "--yes") {
      yes = true;
      continue;
    }

    const equals = argument.indexOf("=");
    const flag = equals === -1 ? argument : argument.slice(0, equals);
    const definition = portByFlag.get(flag);
    if (!definition) throw new Error(`Unknown option: ${argument}`);
    if (requested.has(definition.key)) throw new Error(`${flag} was supplied more than once.`);

    const value = equals === -1 ? args[++index] : argument.slice(equals + 1);
    if (value === undefined || value.startsWith("--")) throw new Error(`${flag} requires a port value.`);
    requested.set(definition.key, value.toLowerCase() === "default"
      ? definition.default
      : parsePort(value, definition.key));
  }

  return { requested, yes, help };
}

function localUrlMatches(value, binding) {
  if (!value?.trim()) return true;
  try {
    const url = new URL(value);
    const expectedPath = binding.pathname.replace(/\/$/, "") || "/";
    const actualPath = url.pathname.replace(/\/$/, "") || "/";
    return url.protocol === "http:" && url.hostname === binding.hostname &&
      actualPath === expectedPath && !url.username && !url.password && !url.search && !url.hash;
  } catch {
    return false;
  }
}

function buildUpdates(envValues, oldPorts, requested) {
  const updates = new Map();
  for (const [key, value] of requested) {
    if (value !== oldPorts.get(key) || !envValues.has(key)) updates.set(key, value);
  }

  const skippedUrls = [];
  for (const binding of managedUrls) {
    if (!requested.has(binding.portKey)) continue;
    const current = envValues.get(binding.key);
    if (!localUrlMatches(current, binding)) {
      skippedUrls.push(binding.key);
      continue;
    }
    const port = requested.get(binding.portKey);
    const value = binding.key === "KEYCLOAK_ADMIN_CONSOLE_URL"
      ? `http://${binding.hostname}:${port}/admin/master/console/`
      : `http://${binding.hostname}:${port}`;
    if (current !== value) updates.set(binding.key, value);
  }
  return { updates, skippedUrls };
}

function validateUniquePorts(values) {
  const owners = new Map();
  for (const definition of ports) {
    const value = values.get(definition.key);
    const assigned = owners.get(value) || [];
    assigned.push(definition.label);
    owners.set(value, assigned);
  }
  const conflicts = [...owners].filter(([, assigned]) => assigned.length > 1);
  if (conflicts.length) {
    throw new Error(conflicts.map(([port, assigned]) => `Port ${port} is assigned to ${assigned.join(" and ")}`).join("; ") + ".");
  }
  for (const [port, assigned] of owners) {
    if (port === "80" || port === "443") {
      throw new Error(`Port ${port} is reserved for the shared Caddy HTTPS edge (${assigned.join(", ")}). Choose another host port.`);
    }
  }
}

function probePort(port) {
  return new Promise(resolve => {
    const server = createServer();
    server.once("error", error => resolve(error.code || "unavailable"));
    server.listen({ host: "127.0.0.1", port: Number(port), exclusive: true }, () => {
      server.close(error => resolve(error?.code || null));
    });
  });
}

async function checkRequestedPorts(requested, oldPorts, finalPorts) {
  const portsBeingReleased = new Set(ports
    .filter(definition => finalPorts.get(definition.key) !== oldPorts.get(definition.key))
    .map(definition => oldPorts.get(definition.key)));
  for (const [key, port] of requested) {
    if (port === oldPorts.get(key) || portsBeingReleased.has(port)) continue;
    if (Number(port) < 1024) {
      console.warn(`Port ${port} (${key}) is below 1024; the host may require elevated privileges to bind it.`);
      continue;
    }
    const errorCode = await probePort(port);
    if (errorCode) throw new Error(`Port ${port} (${key}) is unavailable on 127.0.0.1 (${errorCode}). No .env changes were made.`);
  }
}

async function showCurrentPorts(oldPorts) {
  const statuses = await Promise.all(ports.map(async definition => {
    const errorCode = await probePort(oldPorts.get(definition.key));
    const status = errorCode === null
      ? "free"
      : errorCode === "EADDRINUSE" ? "in use" : `not checked (${errorCode})`;
    return { definition, value: oldPorts.get(definition.key), status };
  }));

  console.log("Configured loopback host ports (.env):");
  console.log(" #  Service                  Variable                 Port   Bind status");
  console.log("--- ------------------------ ------------------------ ------ ----------------");
  for (let index = 0; index < statuses.length; index++) {
    const { definition, value, status } = statuses[index];
    console.log(`${String(index + 1).padEnd(3)} ${definition.label.padEnd(24)} ${definition.key.padEnd(24)} ${value.padEnd(6)} ${status}`);
  }
  console.log("'In use' includes this app's containers; 'free' means nothing is bound there right now.\n");
  return statuses;
}

function updateEnvText(source, updates) {
  const newline = source.includes("\r\n") ? "\r\n" : "\n";
  const hadFinalNewline = source.endsWith("\n");
  const lines = source ? source.split(/\r?\n/) : [];
  if (hadFinalNewline) lines.pop();
  const found = new Set();
  const result = lines.map(line => {
    const match = line.match(/^(\s*)([A-Z][A-Z0-9_]*)\s*=(.*)$/);
    if (!match || !updates.has(match[2])) return line;
    const key = match[2];
    found.add(key);
    const comment = match[3].match(/\s+#.*$/)?.[0] || "";
    return `${match[1]}${key}=${updates.get(key)}${comment}`;
  });
  for (const [key, value] of updates) {
    if (!found.has(key)) result.push(`${key}=${value}`);
  }
  return result.join(newline) + (hadFinalNewline || result.length > lines.length ? newline : "");
}

async function readEnvironment() {
  let file;
  try {
    file = await open(environmentFile, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0));
  } catch (error) {
    if (error.code === "ENOENT") throw new Error(".env was not found. Run npm run setup:prepare first.");
    throw error;
  }
  try {
    const info = await file.stat();
    if (!info.isFile()) throw new Error(".env must be a regular file.");
    if (process.platform !== "win32" && (info.mode & 0o777) !== 0o600) await file.chmod(0o600);
    return await file.readFile("utf8");
  } finally {
    await file.close();
  }
}

async function writeEnvironment(source) {
  const temporaryFile = path.join(repositoryRoot, `.env.${randomBytes(16).toString("hex")}.tmp`);
  try {
    await writeFile(temporaryFile, source, { flag: "wx", mode: 0o600 });
    await rename(temporaryFile, environmentFile);
  } finally {
    await rm(temporaryFile, { force: true });
  }
}

function selectedPorts(answer) {
  const value = answer.trim().toLowerCase();
  if (!value) return [];
  if (value === "all") return ports;
  const selected = new Set();
  for (const part of value.split(/[\s,]+/)) {
    if (!/^\d+$/.test(part)) throw new Error(`Choose row numbers 1-${ports.length}, 'all', or press Enter to cancel.`);
    const index = Number(part);
    if (index < 1 || index > ports.length) throw new Error(`Row ${part} is not in the displayed port list.`);
    selected.add(index - 1);
  }
  return [...selected].sort((left, right) => left - right).map(index => ports[index]);
}

async function promptForPorts(oldPorts) {
  if (!stdin.isTTY || !stdout.isTTY) {
    throw new Error("Run interactively with npm run ports:configure, or provide port flags and --yes.");
  }
  const rl = createInterface({ input: stdin, output: stdout, crlfDelay: Infinity });
  const requested = new Map();
  try {
    let choices;
    while (true) {
      const answer = await rl.question(`Select rows to change (comma-separated), 'all', or Enter to cancel: `);
      try {
        choices = selectedPorts(answer);
        break;
      } catch (error) {
        console.log(error.message);
      }
    }
    for (const definition of choices) {
      let answer;
      while (true) {
        answer = (await rl.question(`${definition.label} ${definition.flag} [${oldPorts.get(definition.key)}] (new port, 'default', or Enter to keep): `)).trim();
        if (!answer) break;
        if (answer.toLowerCase() === "default") {
          requested.set(definition.key, definition.default);
          break;
        }
        try {
          requested.set(definition.key, parsePort(answer, definition.key));
          break;
        } catch (error) {
          console.log(error.message);
        }
      }
    }
  } finally {
    rl.close();
  }
  return requested;
}

async function confirmChanges() {
  if (!stdin.isTTY || !stdout.isTTY) return false;
  const rl = createInterface({ input: stdin, output: stdout, crlfDelay: Infinity });
  try {
    const answer = await rl.question("Apply these changes to .env? [y/N] ");
    return /^y(es)?$/i.test(answer.trim());
  } finally {
    rl.close();
  }
}

function printHelp() {
  console.log(`Usage: npm run ports:configure [-- <options>]\n\nWith no options, lists configured host ports and bind status, then lets you select rows to change.\n\nOptions (use one or more):\n${ports.map(port => `  ${port.flag} <port>  ${port.label}`).join("\n")}\n  Use 'default' as a value to restore that port's default.\n  --yes               Apply command-line changes without an interactive confirmation.\n  --help              Show this help.\n\nExample: npm run ports:configure -- --app 8080 --keycloak 8085 --yes`);
}

async function main() {
  const args = process.argv.slice(2);
  const options = parseArguments(args);
  if (options.help) return printHelp();

  const source = await readEnvironment();
  const envValues = readManagedValues(source);
  const oldPorts = currentPorts(envValues);
  await showCurrentPorts(oldPorts);
  const requested = args.length ? options.requested : await promptForPorts(oldPorts);
  if (!requested.size) {
    console.log("No port changes selected.");
    return;
  }
  if (args.length && !options.yes && (!stdin.isTTY || !stdout.isTTY)) {
    throw new Error("Add --yes to apply port flags without an interactive confirmation.");
  }

  const finalPorts = new Map(oldPorts);
  for (const [key, value] of requested) finalPorts.set(key, value);
  validateUniquePorts(finalPorts);
  await checkRequestedPorts(requested, oldPorts, finalPorts);

  const { updates, skippedUrls } = buildUpdates(envValues, oldPorts, requested);
  if (!updates.size) {
    console.log("The selected ports and managed local URLs already match .env.");
    return;
  }

  console.log("\nPlanned .env changes:");
  for (const [key, value] of updates) {
    console.log(`  ${key}: ${envValues.get(key) || "(unset)"} -> ${value}`);
  }
  if (skippedUrls.length) {
    console.log(`  Preserved custom URL(s): ${skippedUrls.join(", ")}`);
  }

  if (!options.yes && !await confirmChanges()) {
    console.log("Cancelled; .env was not changed.");
    return;
  }

  await writeEnvironment(updateEnvText(source, updates));
  console.log("\nUpdated .env. No services were restarted.");
  console.log("Apply the change with your usual Docker Compose command and overlays; for the default stack, run: docker compose up -d");
}

main().catch(error => {
  console.error(error instanceof Error ? error.message : String(error));
  process.exitCode = 1;
});
