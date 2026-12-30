import { spawn } from "node:child_process";
import type { Readable } from "node:stream";
import type { Server } from "node:http";

// The container runs Node as its entry point. Python owns the private socket,
// cache writer and scanner. It never needs the HTTP credential or stdio pipes.
export async function supervise(start: () => Promise<Server | undefined>) {
  const env: NodeJS.ProcessEnv = { FIGMA_READY_FD: "3" };
  for (const key of ["PATH", "PYTHONDONTWRITEBYTECODE", "SQLITE_TMPDIR", "FIGMA_PREWARM",
    "FIGMA_AUTO_MIGRATE", "SSL_CERT_FILE", "SSL_CERT_DIR"]) {
    if (process.env[key] !== undefined) env[key] = process.env[key];
  }
  const worker = spawn("/usr/local/bin/python", ["-u", "/app/service.py"], {
    env, detached: true, stdio: ["ignore", 2, 2, "pipe"],
  });
  let http: Server | undefined;
  let stopping = false;
  let exited = false;
  function shutdown(code: number) {
    if (stopping) return;
    stopping = true;
    worker.ref();
    process.stdin.pause();
    const stopWorker = () => {
      if (exited) process.exit(code || 1);
      worker.kill("SIGTERM");
      setTimeout(() => {
        // Cover stuck downloads and scanner descendants, including a blocked pipe.
        if (worker.pid) {
          try { process.kill(-worker.pid, "SIGKILL"); } catch { /* already gone */ }
        }
        process.exit(1);
      }, 20000).unref();
    };
    process.exitCode = code;
    if (!http?.listening) return stopWorker();
    const force = setTimeout(() => http?.closeAllConnections(), 10000);
    http.close(() => {
      clearTimeout(force);
      stopWorker();
    });
  }
  process.on("SIGTERM", () => shutdown(0));
  process.on("SIGINT", () => shutdown(0));
  worker.on("error", () => {
    console.error("Snapshot worker process error");
    process.exit(1);
  });
  worker.once("exit", (code, signal) => {
    exited = true;
    if (!stopping) {
      console.error("Snapshot worker exited unexpectedly", code, signal);
      process.exit(1);
    }
    process.exit(code === 0 ? process.exitCode ?? 0 : 1);
  });

  try {
    const ready = worker.stdio[3] as Readable;
    await new Promise<void>((resolve, reject) => {
      const timer = setTimeout(() => reject(Error("Snapshot startup timed out")), 15000);
      ready.once("data", data => {
        clearTimeout(timer);
        if (data.toString() === "1") resolve();
        else reject(Error("Invalid worker handshake"));
      });
      ready.once("error", reject);
    });
    if (stopping) return;
    http = await start();
    if (http) {
      http.on("error", () => shutdown(1));
    } else {
      // Let pending stdio calls finish after EOF before stopping the worker.
      worker.unref();
      process.once("beforeExit", () => shutdown(0));
    }
  } catch {
    console.error("Unable to start Figma MCP and snapshot worker");
    shutdown(1);
  }
}
