import { addEventListener, removeEventListener } from "@decky/api";
import { PanelSection, PanelSectionRow } from "@decky/ui";
import { useEffect, useState } from "react";
import { getState, listMics, micLevel, saveHearing, stopWakeTest, testWake } from "../api";
import { DeckDropdown } from "../DeckDropdown";
import { DeckRow } from "../DeckRow";
import { errorMessage } from "../retry";
import { defaultHearing, type BackendEvent, type HearingSettings } from "../types";

function wakeOptions(hearing: HearingSettings): { data: string; label: string }[] {
  const models = hearing.wake_models?.length ? hearing.wake_models : defaultHearing().wake_models;
  return models.map((item) => ({ data: item.id, label: item.label }));
}

function speechOptions(hearing: HearingSettings): { data: string; label: string }[] {
  const models = hearing.stt_models?.length ? hearing.stt_models : defaultHearing().stt_models;
  return models.map((model) => ({ data: model, label: model }));
}

function listenStatus(hearing: HearingSettings): string {
  if (!hearing.wake_enabled) {
    return "Wake word is off. Pick a phrase, then turn listening on.";
  }
  if (hearing.wake_error) {
    return hearing.wake_error;
  }
  if (hearing.phase === "listening") {
    return "Listening for the wake word.";
  }
  if (hearing.phase === "paused") {
    return "Listening is paused.";
  }
  if (hearing.phase === "error") {
    return "Wake word is not running. Check the error below, then test again.";
  }
  if (hearing.install_message) {
    return hearing.install_message;
  }
  return "Wake word is on.";
}

export function HearingSection({
  hearing,
  onHearing,
  onError,
}: {
  hearing: HearingSettings;
  onHearing: (hearing: HearingSettings) => void;
  onError: (message: string) => void;
}) {
  const save = async (patch: Partial<HearingSettings>) => {
    try {
      const result = await saveHearing(patch);
      if (!result.ok || !result.hearing) {
        onError(result.error || "Could not save listening settings");
        return;
      }
      onHearing({ ...defaultHearing(), ...hearing, ...result.hearing });
    } catch (err) {
      onError(errorMessage(err, "Could not save listening settings"));
    }
  };

  const percent = Math.round(hearing.sensitivity * 100);
  const [about, setAbout] = useState(false);
  const [mics, setMics] = useState<{ name: string; label: string; default?: boolean }[]>([]);
  const [level, setLevel] = useState(0);
  const [score, setScore] = useState("");
  const [testing, setTesting] = useState(false);
  const progress = Math.round((hearing.install_progress || 0) * 100);
  const installing = Boolean(hearing.install_message) && progress > 0 && progress < 100;
  const wakeChoices = wakeOptions(hearing);
  const speechChoices = speechOptions(hearing);

  useEffect(() => {
    let cancelled = false;
    void listMics().then((result) => {
      if (!cancelled && result.ok) {
        setMics(result.mics || []);
      }
    });
    if (testing) {
      return () => {
        cancelled = true;
      };
    }
    let pending = false;
    const timer = window.setInterval(() => {
      if (pending) {
        return;
      }
      pending = true;
      void micLevel()
        .then((result) => {
          if (!cancelled && result.ok && typeof result.level === "number") {
            setLevel(result.level);
          }
        })
        .finally(() => {
          pending = false;
        });
    }, 700);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [hearing.mic_source, testing]);

  useEffect(() => {
    const listener = addEventListener<[BackendEvent]>("deckling_event", (event) => {
      if (event.type === "hearing" && event.phase === "wake_score") {
        setScore(event.message || (typeof event.score === "number" ? `Score ${event.score}` : ""));
      }
      if (event.type === "hearing" && event.phase === "error" && event.message) {
        onError(event.message);
      }
    });
    return () => removeEventListener("deckling_event", listener);
  }, [onError]);

  useEffect(() => {
    if (!hearing.wake_enabled || !installing) {
      return undefined;
    }
    const timer = window.setInterval(() => {
      void getState().then((loaded) => {
        if (loaded.hearing) {
          onHearing({ ...defaultHearing(), ...hearing, ...loaded.hearing });
        }
      });
    }, 1000);
    return () => window.clearInterval(timer);
  }, [hearing.install_message, hearing.wake_enabled, installing, onHearing]);

  return (
    <PanelSection title="Voice">
      <PanelSectionRow>
        <div>Models download onto this Deck the first time listening is on.</div>
      </PanelSectionRow>
      <DeckRow layout="below" onClick={() => void save({ wake_enabled: !hearing.wake_enabled })}>
        {hearing.wake_enabled ? "Wake word: on" : "Wake word: off"}
      </DeckRow>
      <PanelSectionRow>
        <div style={{ color: hearing.wake_error || hearing.phase === "error" ? "#f2b8b5" : undefined }}>{listenStatus(hearing)}</div>
      </PanelSectionRow>
      <DeckDropdown
        label="Wake word"
        value={hearing.wake_model}
        options={wakeChoices}
        onChange={(id) => void save({ wake_model: id })}
        disabled={wakeChoices.length === 0}
        description={wakeChoices.length === 0 ? "No wake word models are available." : "Pick the phrase Deckling listens for."}
      />
      <DeckDropdown
        label="Microphone"
        value={hearing.mic_source}
        options={[{ data: "", label: "System default" }, ...mics.map((mic) => ({ data: mic.name, label: mic.label }))]}
        onChange={(name) => void save({ mic_source: name })}
      />
      <PanelSectionRow>
        <div>{`Input level ${Math.round(level * 100)}%`}</div>
        <div style={{ height: "8px", background: "#1b2836", borderRadius: "4px", marginTop: "6px" }}>
          <div style={{ width: `${Math.round(level * 100)}%`, height: "8px", background: "#7fd1c3", borderRadius: "4px" }} />
        </div>
      </PanelSectionRow>
      <DeckRow
        layout="below"
        onClick={() => {
          if (testing) {
            setTesting(false);
            void stopWakeTest();
            return;
          }
          setTesting(true);
          setScore("Listening for the wake word…");
          void testWake().then((result) => {
            if (!result.ok) {
              setTesting(false);
              onError(result.error || "Could not test the wake word");
            }
          });
        }}
      >
        {testing ? "Stop wake word test" : "Test wake word"}
      </DeckRow>
      {score ? (
        <PanelSectionRow>
          <div>{score}</div>
        </PanelSectionRow>
      ) : null}
      {hearing.wake_enabled ? (
        <>
          <PanelSectionRow>
            <label>
              {`Sensitivity ${percent}%`}
              <input
                aria-label="Wake word sensitivity"
                type="range"
                min={0}
                max={100}
                value={percent}
                onChange={(event) => void save({ sensitivity: Number(event.target.value) / 100 })}
                style={{ width: "100%" }}
              />
            </label>
          </PanelSectionRow>
          <DeckDropdown
            label="Speech model"
            value={hearing.stt_model}
            options={speechChoices}
            onChange={(model) => void save({ stt_model: model })}
          />
          <DeckRow layout="below" onClick={() => void save({ battery_saver: !hearing.battery_saver })}>
            {hearing.battery_saver ? "Pause while a game is running" : "Keep listening during games"}
          </DeckRow>
          <DeckRow layout="below" onClick={() => void save({ debug_audio: !hearing.debug_audio })}>
            {hearing.debug_audio ? "Debug audio: on" : "Debug audio: off"}
          </DeckRow>
        </>
      ) : null}
      <DeckRow layout="below" onClick={() => void save({ ptt_enabled: !hearing.ptt_enabled })}>
        {hearing.ptt_enabled ? "Push to talk: on" : "Push to talk: off"}
      </DeckRow>
      <DeckRow layout="below" onClick={() => void save({ done_sound: hearing.done_sound === false })}>
        {hearing.done_sound === false ? "Sound when done listening: off" : "Sound when done listening: on"}
      </DeckRow>
      <DeckRow layout="below" onClick={() => void save({ thinking_tick: !hearing.thinking_tick, thinking_tick_set: true })}>
        {hearing.thinking_tick ? "Soft tick while thinking: on" : "Soft tick while thinking: off"}
      </DeckRow>
      {hearing.install_message ? (
        <PanelSectionRow>
          <div>
            {hearing.install_message}
            {installing ? ` ${progress}%` : ""}
          </div>
        </PanelSectionRow>
      ) : null}
      {hearing.wake_error ? (
        <PanelSectionRow>
          <div style={{ color: "#f2b8b5", whiteSpace: "pre-wrap" }}>{hearing.wake_error}</div>
        </PanelSectionRow>
      ) : null}
      <DeckRow layout="below" onClick={() => setAbout((open) => !open)}>
        {about ? "Hide wake word notes" : "Wake word notes"}
      </DeckRow>
      {about ? (
        <PanelSectionRow>
          <div>A custom “hey deckling” model is not bundled. hey jarvis is the built-in word. {hearing.idle_note}</div>
        </PanelSectionRow>
      ) : null}
    </PanelSection>
  );
}
