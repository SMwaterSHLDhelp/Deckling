import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { maxTokensLabel } from "../src/settings/maxTokens.ts";

const editor = readFileSync(new URL("../src/settings/ProviderEditor.tsx", import.meta.url), "utf8");
assert.equal(editor.includes('label="Max tokens"'), false);
assert.equal(editor.includes("mustBeNumeric"), false);
assert.equal(editor.includes("max_tokens:"), false);
assert.equal(editor.includes("maxTokensLabel"), true);

assert.equal(maxTokensLabel("", {}), "Max tokens: Auto (from provider)");
assert.equal(maxTokensLabel("gemini-2.5-flash", {}), "Max tokens: Auto (from provider)");
assert.equal(maxTokensLabel("gemini-2.5-flash", { "gemini-2.5-flash": 65536 }), "Max tokens: Auto (65536 from provider)");

const types = readFileSync(new URL("../src/types.ts", import.meta.url), "utf8");
assert.equal(types.includes("max_tokens?: number"), true);

console.log("max tokens settings check passed");
