import { PanelSection, PanelSectionRow } from "@decky/ui";
import { retryKitten, saveVoice, testVoice } from "../api";
import { DeckDropdown } from "../DeckDropdown";
import { DeckRow } from "../DeckRow";
import { errorMessage } from "../retry";
import type { VoiceSettings } from "../types";

const SPEEDS = [0.8, 1, 1.25, 1.5];

export function VoiceSection({
  voice,
  onVoice,
  onError,
  onNotice,
}: {
  voice: VoiceSettings;
  onVoice: (voice: VoiceSettings) => void;
  onError: (message: string) => void;
  onNotice: (message: string) => void;
}) {
  const save = async (patch: Partial<VoiceSettings>) => {
    try {
      const result = await saveVoice(patch);
      if (!result.ok || !result.voice) {
        onError(result.error || "Could not save voice settings");
        return;
      }
      onVoice(result.voice);
    } catch (err) {
      onError(errorMessage(err, "Could not save voice settings"));
    }
  };

  const engine = voice.voice_enabled ? voice.voice_engine : "off";
  const voices = voice.voice_engine === "kittentts" ? voice.kitten_voices : voice.piper_voices;
  const selected = voice.voice_engine === "kittentts" ? voice.kitten_voice : voice.piper_voice;

  return (
    <PanelSection title="Spoken replies">
      <PanelSectionRow>
        <div>Pick an engine. Voice, speed, and the test line show up for that engine only.</div>
      </PanelSectionRow>
      <DeckDropdown
        label="Spoken replies"
        value={engine}
        options={[
          { data: "off", label: "Off" },
          { data: "piper", label: "Piper" },
          { data: "kittentts", label: "KittenTTS" },
        ]}
        onChange={(next) => {
          if (next === "off") {
            void save({ voice_enabled: false });
            return;
          }
          void save({ voice_enabled: true, voice_engine: next });
        }}
        description={
          engine === "kittentts"
            ? voice.kitten_error || "Smaller neural voices. Piper stays available if this cannot install."
            : undefined
        }
      />
      {engine === "kittentts" && voice.kitten_error ? (
        <DeckRow layout="below" onClick={() => void retry()}>
          Try KittenTTS again
        </DeckRow>
      ) : null}
      {engine !== "off" ? (
        <DeckDropdown
          label="Voice"
          value={selected}
          options={voices.map((id) => ({ data: id, label: id }))}
          onChange={(id) => void save(voice.voice_engine === "kittentts" ? { kitten_voice: id } : { piper_voice: id })}
        />
      ) : null}
      {engine !== "off" ? (
        <DeckDropdown
          label="Speed"
          value={String(voice.voice_speed)}
          options={SPEEDS.map((speed) => ({ data: String(speed), label: String(speed) }))}
          onChange={(speed) => void save({ voice_speed: Number(speed) })}
        />
      ) : null}
      {engine !== "off" ? (
        <DeckRow layout="below" onClick={() => void test()}>
          Test voice
        </DeckRow>
      ) : null}
    </PanelSection>
  );

  async function test() {
    onNotice("Speaking a test line…");
    try {
      const result = await testVoice();
      if (result.voice) {
        onVoice(result.voice);
      }
      if (!result.ok) {
        onError(result.error || "Could not play the test voice");
        return;
      }
      onNotice(result.warning || "Played the test line.");
    } catch (err) {
      onError(errorMessage(err, "Could not play the test voice"));
    }
  }

  async function retry() {
    try {
      const result = await retryKitten();
      if (result.voice) {
        onVoice(result.voice);
      }
      if (!result.ok) {
        onError(result.error || "KittenTTS could not be installed. Piper is still available.");
        return;
      }
      onNotice("KittenTTS is ready. Pick it as the engine, then test the voice.");
    } catch (err) {
      onError(errorMessage(err, "KittenTTS could not be installed. Piper is still available."));
    }
  }
}
