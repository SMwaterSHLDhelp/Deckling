import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const picker = readFileSync(new URL("../src/ModelPicker.tsx", import.meta.url), "utf8");
assert.equal(picker.includes("Custom model id"), false);
assert.equal(picker.includes("TextField"), false);
assert.equal(picker.includes("DeckDropdown"), true);
assert.equal(picker.includes("sees the screen"), true);

const qam = readFileSync(new URL("../src/chat/ChatPanel.tsx", import.meta.url), "utf8");
assert.equal(qam.includes("Stop AI Control"), true);
assert.equal(qam.includes("Taking photo"), true);
assert.equal(qam.includes("Look at my screen"), true);
assert.equal(qam.includes("Push to talk"), true);
assert.equal(qam.includes("Settings"), true);
assert.equal(qam.includes("DeckDropdown"), false);
assert.equal(qam.includes("Refresh models"), false);
assert.equal(qam.includes("AI game control: on"), false);
assert.equal(qam.includes("AI game control is off"), false);
assert.equal(qam.includes("Opens the on-screen keyboard"), false);
assert.equal(qam.includes("Working on your message"), false);
assert.equal(qam.includes("Stop listening"), false);
assert.equal(qam.includes("ButtonItem"), true);
assert.equal(qam.includes("PanelSection"), true);
assert.equal(qam.includes("PanelSectionRow"), true);
assert.equal(qam.includes("DeckRow"), false);
assert.equal(qam.includes("deckling-row"), false);
assert.equal(qam.includes('layout="below"'), true);

const settings = readFileSync(new URL("../src/settings/SettingsPage.tsx", import.meta.url), "utf8");
assert.equal(settings.includes("Game control"), true);
assert.equal(settings.includes("AI game control: off"), true);
assert.equal(settings.includes("DeckDropdown"), true);

console.log("model picker and qam check passed");
