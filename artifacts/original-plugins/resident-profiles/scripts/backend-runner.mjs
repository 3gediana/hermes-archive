// Hermes backend runner entry point. Production is Hermes-only and fail-closed.
import { runBackendAgent as runHermesBackendAgent } from "./backend-runner-hermes.mjs";

export async function runBackendAgent(params) {
  return runHermesBackendAgent(params);
}
