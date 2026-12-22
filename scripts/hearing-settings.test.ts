import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const hearing = readFileSync(new URL("../src/settings/HearingSection.tsx", import.meta.url), "utf8");
assert.equal(hearing.includes('label="Wake word"'), true);
assert.equal(hearing.includes("DeckDropdown"), true);
assert.equal(hearing.includes("hearing.wake_models.map"), false);
assert.equal(hearing.includes("defaultHearing().wake_models"), true);
assert.equal(hearing.includes("Pick the phrase Deckling listens for."), true);
assert.equal(hearing.includes("{hearing.wake_enabled ? ("), true);
assert.equal(hearing.includes('label="Wake word"') && hearing.indexOf('label="Wake word"') < hearing.indexOf("{hearing.wake_enabled ? ("), true);

const dropdown = readFileSync(new URL("../src/DeckDropdown.tsx", import.meta.url), "utf8");
assert.equal(dropdown.includes("optionValue"), true);
assert.equal(dropdown.includes("TextField"), false);

const settings = readFileSync(new URL("../src/settings/SettingsPage.tsx", import.meta.url), "utf8");
assert.equal(settings.includes("defaultHearing(), ...hearing"), true);

console.log("hearing settings check passed");
