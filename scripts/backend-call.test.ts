import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const api = readFileSync(new URL("../src/api.ts", import.meta.url), "utf8");
assert.equal(api.includes('BACKEND_DOWN = "Backend not responding."'), true);
assert.equal(api.includes("PROBE_MS = 90000"), true);
assert.equal(api.includes("backendAnswered"), true);
assert.equal(api.includes("did not finish in time"), true);
assert.equal(api.includes('"test_provider", false, PROBE_MS'), true);
assert.equal(api.includes('"list_models", false, PROBE_MS'), true);
assert.equal(api.includes('"detect_vision", false, PROBE_MS'), true);
assert.equal(api.includes('"health", true, CALL_MS, false'), true);
assert.equal(api.includes('"set_game_context", true'), true);
assert.equal(api.includes('"set_hearing_activity", true'), true);
assert.equal(api.includes("recentlyAnswered"), true);
assert.equal(api.includes("noteReply"), true);

const hearing = readFileSync(new URL("../src/settings/HearingSection.tsx", import.meta.url), "utf8");
assert.equal(hearing.includes("if (pending)"), true);

const page = readFileSync(new URL("../src/settings/SettingsPage.tsx", import.meta.url), "utf8");
assert.equal(page.includes("function backendUnreachable"), true);
assert.equal(page.includes("/backend not responding/i"), true);
assert.equal(page.includes("backend not responding|timed out"), false);
assert.equal(page.includes("refreshHealth()"), true);
assert.equal(page.includes("setInterval"), true);

const plugin = readFileSync(new URL("../main.py", import.meta.url), "utf8");
assert.equal(plugin.includes("async def _tcall"), true);
assert.equal(plugin.includes('await self._tcall("detect_vision"'), true);
assert.equal(plugin.includes('await self._tcall("mic_level")'), true);
assert.equal(plugin.includes('await self._tcall("set_game_context"'), true);
assert.equal(plugin.includes('"look_at_screen"') && plugin.includes("await self._acall("), true);

console.log("backend call check passed");
