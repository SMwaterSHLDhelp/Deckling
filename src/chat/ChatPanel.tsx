import { addEventListener, removeEventListener, toaster } from "@decky/api";
import { Navigation, PanelSection, PanelSectionRow, TextField } from "@decky/ui";
import { useEffect, useRef, useState } from "react";
import {
  cancelChat,
  getState,
  listModels,
  lookAtScreen,
  newSession,
  pushToTalk,
  saveInput,
  sendMessage,
  setHearingActivity,
  stopListening,
  stopSpeaking,
} from "../api";
import { DeckDropdown } from "../DeckDropdown";
import { DeckRow } from "../DeckRow";
import { fieldValue } from "../form";
import { nextStep } from "../hints";
import {
  bindStopChord,
  emergencyStop,
  mountControlOverlay,
  watchManualOverride,
} from "../inputControl";
import { inputBanner } from "../inputLogic";
import { renderMarkdown } from "../markdown";
import { PRESET_KEY } from "../onboarding";
import { bindHearingChord, bindSleep } from "../hearing";
import { errorMessage, sleep, withRetry } from "../retry";
import { bindScreenChord, prepareScreenCapture, trySteamScreenshot, wantsScreenLook } from "../screenHelp";
import { GAME_EVENT, syncFocusedGame } from "../gameWatch";
import { newRequestId, runningGameName } from "../steam";
import type { AppState, BackendEvent, ChatMessage, ContextSettings, InputSettings, NowPlaying } from "../types";
import { defaultChats, defaultContext, defaultHearing, defaultInput, defaultVoice, defaultWeb } from "../types";
import { ChatList, type SessionResult } from "./ChatList";

type GameSyncDetail = SessionResult & {
  game?: NowPlaying | null;
  suggestions?: string[];
  context?: ContextSettings;
  notice?: string;
  focused?: boolean;
};

function thinkingBubble(id: string, status: string): ChatMessage {
  return { id, role: "assistant", content: "", created_at: Date.now() / 1000, status };
}

const emptyState = (): AppState => ({
  catalog: [],
  providers: [],
  default_provider_id: "",
  default_model: "",
  system_prompt: "",
  current_session_id: "",
  sessions: [],
  messages: [],
  voice: defaultVoice(),
  hearing: defaultHearing(),
  context: defaultContext(),
  game: null,
  suggestions: [],
  web: defaultWeb(),
  chats: defaultChats(),
  input: defaultInput(),
});

export function ChatPanel() {
  const [state, setState] = useState<AppState>(emptyState);
  const [providerId, setProviderId] = useState("");
  const [model, setModel] = useState("");
  const [models, setModels] = useState<string[]>([]);
  const [draft, setDraft] = useState("");
  const [error, setError] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [loading, setLoading] = useState(true);
  const [modelsLoading, setModelsLoading] = useState(false);
  const [modelsError, setModelsError] = useState("");
  const [modelReload, setModelReload] = useState(0);
  const [visionModels, setVisionModels] = useState<string[]>([]);
  const [suggestions, setSuggestions] = useState<string[]>([]);
  const [speaking, setSpeaking] = useState(false);
  const [switchNote, setSwitchNote] = useState("");
  const [capturing, setCapturing] = useState(false);
  const [chatsOpen, setChatsOpen] = useState(false);
  const speakingRef = useRef(false);
  speakingRef.current = speaking;
  const requestRef = useRef<string | null>(null);
  const streamSession = useRef("");
  const sessionRef = useRef("");
  const bottomRef = useRef<HTMLDivElement>(null);
  const lookRef = useRef<(question?: string) => Promise<void>>(async () => {});
  const sleepingRef = useRef(false);

  useEffect(() => {
    sessionRef.current = state.current_session_id;
  }, [state.current_session_id]);

  useEffect(() => {
    const listener = addEventListener<[BackendEvent]>("deckling_event", (event) => {
      if (
        event.type === "chat_delta" &&
        event.request_id === requestRef.current &&
        event.text &&
        (!streamSession.current || streamSession.current === sessionRef.current)
      ) {
        const delta = event.text;
        const requestId = event.request_id;
        setState((prev) => {
          const messages = [...prev.messages];
          const last = messages[messages.length - 1];
          if (last && last.role === "assistant" && last.id === requestId) {
            messages[messages.length - 1] = { ...last, content: last.content + delta };
          } else {
            messages.push({
              id: requestId,
              role: "assistant",
              content: delta,
              created_at: Date.now() / 1000,
            });
          }
          return { ...prev, messages };
        });
        return;
      }
      if (event.type === "status" && event.request_id === requestRef.current) {
        const label = event.message || "Thinking...";
        const requestId = event.request_id;
        setState((prev) => {
          const messages = [...prev.messages];
          const index = messages.findIndex((item) => item.id === requestId && item.role === "assistant");
          if (index >= 0) {
            messages[index] = { ...messages[index], status: label };
          } else {
            messages.push(thinkingBubble(requestId, label));
          }
          return { ...prev, messages };
        });
        return;
      }
      if (event.type === "chat_done" && event.request_id === requestRef.current) {
        requestRef.current = null;
        setStreaming(false);
        if (event.session_id && event.session_id === sessionRef.current && event.messages) {
          setState((prev) => ({
            ...prev,
            messages: event.messages ?? prev.messages,
            sessions: event.sessions ?? prev.sessions,
          }));
        } else if (event.sessions) {
          setState((prev) => ({ ...prev, sessions: event.sessions ?? prev.sessions }));
        }
        return;
      }
      if (event.type === "chat_error" && event.request_id === requestRef.current) {
        const requestId = event.request_id;
        requestRef.current = null;
        setStreaming(false);
        setError(event.error || "The provider returned an error");
        setState((prev) => ({
          ...prev,
          messages: prev.messages.filter((item) => item.id !== requestId || item.content),
        }));
        return;
      }
      if (event.type === "hearing") {
        if (event.phase) {
          setState((prev) => ({
            ...prev,
            hearing: {
              ...prev.hearing,
              phase: event.phase || prev.hearing.phase,
              install_message:
                event.phase === "install" ? event.message || prev.hearing.install_message : prev.hearing.install_message,
            },
          }));
        }
        if (event.phase === "error" && event.message) {
          const text = nextStep(event.message);
          setError(text);
          toaster.toast({ title: "Deckling", body: text, duration: 6000 });
        }
        if (event.phase === "sending" && event.request_id) {
          const requestId = event.request_id;
          requestRef.current = requestId;
          setStreaming(true);
          const transcript = event.transcript || event.message || "";
          if (transcript) {
            setState((prev) => ({
              ...prev,
              messages: [
                ...prev.messages,
                {
                  id: `voice-${requestId}`,
                  role: "user",
                  content: transcript,
                  created_at: Date.now() / 1000,
                },
                thinkingBubble(requestId, "Thinking..."),
              ],
            }));
          }
        }
        if (event.phase === "screen" && event.transcript) {
          void lookRef.current(event.transcript);
        }
        if (event.phase === "cancelled") {
          setStreaming(false);
          requestRef.current = null;
          void getState().then((loaded) => {
            if (loaded.ok) {
              setState((prev) => ({ ...prev, messages: loaded.messages, sessions: loaded.sessions }));
            }
          });
        }
        return;
      }
      if (event.type === "speech") {
        setSpeaking(event.status === "started");
        if (event.status === "error" && event.error) {
          setError(event.error);
        }
      }
      if (event.type === "input" && event.input) {
        setState((prev) => ({ ...prev, input: { ...defaultInput(), ...prev.input, ...event.input } }));
      }
      if (event.type === "toast" && event.message === "Taking photo") {
        setCapturing(true);
      }
      if (event.type === "status" && event.message === "Looking at your screen...") {
        setCapturing(true);
      }
    });
    return () => removeEventListener("deckling_event", listener);
  }, []);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      setLoading(true);
      let lastError = "Could not load Deckling";
      for (let attempt = 0; attempt < 3; attempt += 1) {
        try {
          const loaded = await withRetry(() => getState(), 1);
          if (cancelled) {
            return;
          }
          if (loaded.ok) {
            setState({
              ...loaded,
              catalog: loaded.catalog || [],
              providers: loaded.providers || [],
              messages: loaded.messages || [],
              sessions: loaded.sessions || [],
              voice: { ...defaultVoice(), ...(loaded.voice || {}) },
              hearing: { ...defaultHearing(), ...(loaded.hearing || {}) },
              context: { ...defaultContext(), ...(loaded.context || {}) },
              game: loaded.game || null,
              suggestions: loaded.suggestions || [],
              web: { ...defaultWeb(), ...(loaded.web || {}) },
              chats: { ...defaultChats(), ...(loaded.chats || {}) },
              input: { ...defaultInput(), ...(loaded.input || {}) },
            });
            const initial = loaded.default_provider_id || loaded.providers[0]?.id || "";
            setProviderId(initial);
            const provider = loaded.providers.find((item) => item.id === initial);
            setModel(loaded.default_model || provider?.default_model || "");
            setError("");
            setLoading(false);
            return;
          }
          lastError = loaded.error || lastError;
          if (loaded.providers) {
            setState((prev) => ({
              ...prev,
              ...loaded,
              voice: { ...defaultVoice(), ...(loaded.voice || prev.voice) },
              hearing: { ...defaultHearing(), ...(loaded.hearing || prev.hearing) },
              context: { ...defaultContext(), ...(loaded.context || prev.context) },
              game: loaded.game ?? prev.game,
              suggestions: loaded.suggestions || prev.suggestions,
              web: { ...defaultWeb(), ...(loaded.web || prev.web) },
              chats: { ...defaultChats(), ...(loaded.chats || prev.chats) },
              input: { ...defaultInput(), ...(loaded.input || prev.input) },
            }));
          }
        } catch (err) {
          lastError = errorMessage(err, lastError);
        }
        if (attempt < 2) {
          await sleep(400 * (attempt + 1));
        }
      }
      if (!cancelled) {
        setLoading(false);
        setError(lastError);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => bindScreenChord(() => void lookRef.current()), []);

  useEffect(() => {
    const offChord = bindHearingChord(() => {
      if (speakingRef.current) {
        speakingRef.current = false;
        setSpeaking(false);
        void stopSpeaking();
        return;
      }
      void pushToTalk();
    });
    const offSleep = bindSleep((sleeping) => {
      sleepingRef.current = sleeping;
      void setHearingActivity(Boolean(runningGameName()), sleeping);
    });
    const timer = window.setInterval(() => {
      void setHearingActivity(Boolean(runningGameName()), sleepingRef.current);
    }, 5000);
    void setHearingActivity(Boolean(runningGameName()), sleepingRef.current);
    return () => {
      offChord();
      offSleep();
      window.clearInterval(timer);
    };
  }, []);

  useEffect(() => {
    const onGame = (event: Event) => {
      const detail = (event as CustomEvent<GameSyncDetail>).detail;
      if (!detail?.ok) {
        return;
      }
      if (detail.notice) {
        setSwitchNote(detail.notice);
      }
      const local = detail.game;
      setState((prev) => ({
        ...prev,
        game: local === undefined ? prev.game : local,
        suggestions: detail.suggestions || [],
        context: detail.context ? { ...defaultContext(), ...detail.context } : prev.context,
        sessions: detail.sessions || prev.sessions,
        input: (detail as GameSyncDetail & { input?: InputSettings }).input
          ? { ...defaultInput(), ...(detail as GameSyncDetail & { input?: InputSettings }).input }
          : prev.input,
      }));
      if (detail.focused && detail.current_session_id && detail.messages) {
        applyOpened(detail);
      }
    };
    window.addEventListener(GAME_EVENT, onGame);
    void syncFocusedGame(true);
    return () => window.removeEventListener(GAME_EVENT, onGame);
  }, []);

  useEffect(() => {
    if (!switchNote) {
      return;
    }
    const timer = window.setTimeout(() => setSwitchNote(""), 6000);
    return () => window.clearTimeout(timer);
  }, [switchNote]);

  useEffect(() => {
    if (!providerId) {
      setModels([]);
      return;
    }
    let cancelled = false;
    setModelsLoading(true);
    setModelsError("");
    void (async () => {
      try {
        const result = await withRetry(() => listModels(providerId), 2);
        if (cancelled) {
          return;
        }
        if (!result.ok) {
          setModelsError(result.error || "Could not list models");
          setModels([]);
          setVisionModels([]);
          return;
        }
        const found = result.models || [];
        setModels(found);
        setVisionModels(result.vision_models || []);
        setModel((current) => current || found[0] || "");
      } catch (err) {
        if (!cancelled) {
          setModelsError(errorMessage(err, "Could not list models"));
        }
      } finally {
        if (!cancelled) {
          setModelsLoading(false);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [providerId, modelReload]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ block: "nearest" });
  }, [state.messages, streaming]);

  useEffect(() => {
    if (!streaming) {
      setCapturing(false);
    }
  }, [streaming]);

  const controlLive = Boolean(state.input.active || state.input.loop_running);
  const banner = capturing ? "Taking photo" : inputBanner(state.input);

  useEffect(() => {
    return mountControlOverlay(controlLive ? banner || "AI is controlling the game" : "", () => {
      void stopControl();
    });
  }, [controlLive, banner]);

  useEffect(() => bindStopChord(() => void stopControl()), []);

  useEffect(() => watchManualOverride(() => controlLive, () => void stopControl()), [controlLive]);

  const look = async (question: string, nextModel?: string) => {
    if (streaming && requestRef.current) {
      const previous = requestRef.current;
      requestRef.current = null;
      setStreaming(false);
      try {
        await cancelChat(previous);
      } catch {
        // The previous look can stay stuck. This one still starts.
      }
    }
    if (!providerId) {
      setError("Add a provider in settings first");
      return;
    }
    if (!state.voice.screen_capture) {
      setError("Screen capture is turned off in settings.");
      return;
    }
    const modelId = nextModel || model;
    if (nextModel) {
      setModel(nextModel);
    }
    const requestId = newRequestId();
    requestRef.current = requestId;
    setStreaming(true);
    setCapturing(true);
    setError("");
    setSuggestions([]);
    setState((prev) => ({
      ...prev,
      messages: [...prev.messages, thinkingBubble(requestId, "Taking photo")],
    }));
    try {
      await stopSpeaking();
      toaster.toast({ title: "Deckling", body: "Taking photo", duration: 2500 });
      const snapshot = await syncFocusedGame(true);
      const shot = await prepareScreenCapture(() => Navigation.CloseSideMenus(), sleep, trySteamScreenshot);
      setState((prev) => ({
        ...prev,
        messages: prev.messages.map((item) =>
          item.id === requestId ? { ...item, status: "Looking at your screen..." } : item,
        ),
      }));
      const result = await lookAtScreen(providerId, modelId, question, requestId, snapshot.name, shot || "", true);
      if (!result.ok) {
        requestRef.current = null;
        setStreaming(false);
        setCapturing(false);
        setError(result.error || "Could not look at the screen");
        setSuggestions(result.suggestions || []);
        setState((prev) => ({ ...prev, messages: prev.messages.filter((item) => item.id !== requestId) }));
        return;
      }
      setDraft("");
      if (result.messages) {
        setState((prev) => ({
          ...prev,
          messages: result.messages ?? prev.messages,
          sessions: result.sessions ?? prev.sessions,
        }));
      }
    } catch (err) {
      requestRef.current = null;
      setStreaming(false);
      setCapturing(false);
      setError(errorMessage(err, "Could not look at the screen"));
      setState((prev) => ({ ...prev, messages: prev.messages.filter((item) => item.id !== requestId) }));
    } finally {
      setCapturing(false);
    }
  };
  lookRef.current = (question?: string) => look(question ?? draft);

  const send = async (text = draft) => {
    if (streaming) {
      return;
    }
    if (wantsScreenLook(text)) {
      await look(text);
      return;
    }
    if (!providerId) {
      setError(nextStep("Add a provider in settings first"));
      return;
    }
    if (!text.trim()) {
      setError("Type a message first");
      return;
    }
    const requestId = newRequestId();
    requestRef.current = requestId;
    streamSession.current = sessionRef.current;
    setStreaming(true);
    setError("");
    let result;
    try {
      const snapshot = await syncFocusedGame(true);
      result = await sendMessage(providerId, model, text, requestId, snapshot.name);
    } catch (err) {
      requestRef.current = null;
      setStreaming(false);
      setError(nextStep(errorMessage(err, "Could not send. Check the provider, then try again.")));
      return;
    }
    if (!result.ok) {
      requestRef.current = null;
      setStreaming(false);
      setError(nextStep(result.error || "Could not send. Check the provider, then try again."));
      return;
    }
    setDraft("");
    setState((prev) => ({
      ...prev,
      messages: [...(result.messages || prev.messages), thinkingBubble(requestId, "Thinking...")],
      sessions: result.sessions ?? prev.sessions,
    }));
  };

  const stopTalking = async () => {
    speakingRef.current = false;
    setSpeaking(false);
    try {
      await stopSpeaking();
    } catch (err) {
      setError(nextStep(errorMessage(err, "Could not stop talking. Try again.")));
    }
  };

  const stop = async () => {
    setSpeaking(false);
    try {
      await stopSpeaking();
      const requestId = requestRef.current;
      if (requestId) {
        await cancelChat(requestId);
      }
      await emergencyStop("Stopped.");
    } catch (err) {
      setError(nextStep(errorMessage(err, "Could not stop. Try again.")));
    }
  };

  const stopControl = async () => {
    const next = await emergencyStop("AI control stopped.");
    if (next) {
      setState((prev) => ({ ...prev, input: { ...defaultInput(), ...next } }));
    }
    const requestId = requestRef.current;
    if (requestId) {
      try {
        await cancelChat(requestId);
      } catch {
        // The overlay already asked the backend to release the pad.
      }
    }
  };

  const openSettings = (preset?: string) => {
    if (preset) {
      try {
        sessionStorage.setItem(PRESET_KEY, preset);
      } catch {
        // The settings page still has the same presets.
      }
    }
    Navigation.CloseSideMenus();
    Navigation.Navigate("/deckling/settings");
  };

  const currentProvider = state.providers.find((item) => item.id === providerId);
  const micLabel =
    speaking
      ? "Speaking"
      : state.hearing.phase === "listening"
        ? "Listening"
        : state.hearing.phase === "recording"
          ? "Hearing you"
          : state.hearing.phase === "transcribing"
            ? "Transcribing"
            : state.hearing.phase === "paused"
              ? "Paused"
              : "Mic";

  function applyOpened(result: SessionResult) {
    if (!result.ok || !result.messages || !result.current_session_id) {
      setError(result.error || "Could not open that conversation");
      return;
    }
    setState((prev) => ({
      ...prev,
      current_session_id: result.current_session_id || prev.current_session_id,
      messages: result.messages || [],
      sessions: result.sessions || prev.sessions,
    }));
    if (result.remember_model !== false) {
      if (result.provider_id) {
        setProviderId(result.provider_id);
      }
      if (result.model) {
        setModel(result.model);
      }
    }
  }

  const sessionTitle =
    state.sessions.find((item) => item.id === state.current_session_id)?.title || "Chat";

  return (
    <>
      <style>{`
        .deckling-qam { font-size: 16px; line-height: 1.35; }
        .deckling-banner {
          margin: 8px 0;
          padding: 10px 12px;
          border-radius: 8px;
          font-size: 16px;
          font-weight: 600;
        }
        .deckling-banner.capture { background: #1b3a4a; color: #d7f3ee; }
        .deckling-banner.switch { background: #1b2836; color: #fff; }
        .deckling-banner.control { background: #9b1c1c; color: #fff; }
        .deckling-banner.think { background: #15202b; color: #c7d5e0; }
        .deckling-bubble p { margin: 0 0 8px; }
        .deckling-bubble ul { margin: 0 0 8px; padding-left: 18px; }
        .deckling-bubble pre { margin: 0 0 8px; padding: 8px; overflow-x: auto; background: #0e141b; border-radius: 6px; }
        .deckling-bubble code { font-size: 14px; }
        .deckling-dots span {
          display: inline-block;
          width: 6px;
          height: 6px;
          margin-right: 4px;
          border-radius: 50%;
          background: #8b9bb4;
          animation: deckling-blink 1.2s infinite;
        }
        .deckling-dots span:nth-child(2) { animation-delay: 0.2s; }
        .deckling-dots span:nth-child(3) { animation-delay: 0.4s; }
        @keyframes deckling-blink {
          0%, 80%, 100% { opacity: 0.2; }
          40% { opacity: 1; }
        }
      `}</style>
      <div className="deckling-qam">
      {banner ? (
        <div className={`deckling-banner ${capturing ? "capture" : controlLive ? "control" : "think"}`}>{banner}</div>
      ) : null}
      {switchNote ? <div className="deckling-banner switch">{switchNote}</div> : null}
      {streaming && !capturing ? <div className="deckling-banner think">Working on your message…</div> : null}

      <PanelSection title={state.game?.name || "Deckling"}>
        {loading ? (
          <PanelSectionRow>
            <div>Loading…</div>
          </PanelSectionRow>
        ) : null}
        <PanelSectionRow>
          <div>
            <div style={{ fontSize: "18px", fontWeight: 600 }}>{sessionTitle}</div>
            {state.game?.rich_presence ? <div style={{ opacity: 0.8, marginTop: "4px" }}>{state.game.rich_presence}</div> : null}
            {state.game?.achievements_total ? (
              <div style={{ opacity: 0.8, marginTop: "4px" }}>
                {`Achievements ${state.game.achievements_unlocked ?? 0}/${state.game.achievements_total}`}
              </div>
            ) : null}
          </div>
        </PanelSectionRow>
        {state.providers.length === 0 && !loading ? (
          <DeckRow layout="below" onClick={() => openSettings()}>
            Add a provider in Settings
          </DeckRow>
        ) : null}
        {state.providers.length > 0 ? (
          <>
            <DeckDropdown
              label="Provider"
              value={providerId}
              options={state.providers.map((item) => ({ data: item.id, label: item.name }))}
              onChange={(id) => {
                setProviderId(id);
                const next = state.providers.find((item) => item.id === id);
                setModel(next?.default_model || "");
              }}
            />
            <DeckDropdown
              label="Model"
              value={model}
              options={(models.includes(model) || !model ? models : [model, ...models]).map((id) => ({
                data: id,
                label: visionModels.includes(id) ? `${id} · sees the screen` : id,
              }))}
              onChange={setModel}
              disabled={modelsLoading}
              description={modelsError || (modelsLoading ? "Loading models…" : currentProvider?.name)}
            />
            {modelsError ? (
              <DeckRow layout="below" onClick={() => setModelReload((value) => value + 1)}>
                Refresh models
              </DeckRow>
            ) : null}
          </>
        ) : null}
      </PanelSection>

      {controlLive ? (
        <PanelSection title="AI control">
          <DeckRow layout="below" onClick={() => void stopControl()}>
            Stop AI Control
          </DeckRow>
        </PanelSection>
      ) : null}

      <PanelSection title="Chat">
        {speaking ? (
          <DeckRow layout="below" onClick={() => void stopTalking()}>
            Stop talking
          </DeckRow>
        ) : null}
        {state.messages.length === 0 ? (
          <PanelSectionRow>
            <div>
              {state.providers.length === 0
                ? "Add a provider and I'll be right here."
                : "Ask about the game, look at the screen, or talk."}
            </div>
          </PanelSectionRow>
        ) : (
          state.messages.map((message) => (
            <MessageBubble key={message.id} message={message} live={streaming && message.id === requestRef.current} />
          ))
        )}
        <div ref={bottomRef} />
        {error ? (
          <PanelSectionRow>
            <div style={{ color: "#f2b8b5", whiteSpace: "pre-wrap" }}>{error}</div>
          </PanelSectionRow>
        ) : null}
        {suggestions.map((id) => (
          <DeckRow key={id} layout="below" onClick={() => void look(draft, id)}>
            {`Switch to ${id}`}
          </DeckRow>
        ))}
      </PanelSection>

      <PanelSection title="Message">
        {streaming ? (
          <DeckRow layout="below" onClick={() => void stop()}>
            Stop
          </DeckRow>
        ) : null}
        <PanelSectionRow>
          <TextField
            key="chat-ask"
            label="Ask"
            description="Opens the on-screen keyboard"
            value={draft}
            disabled={streaming}
            onChange={(event) => setDraft(fieldValue(event))}
          />
        </PanelSectionRow>
        {streaming ? null : (
          <DeckRow layout="below" disabled={!providerId} onClick={() => void send()}>
            Send
          </DeckRow>
        )}
        <DeckRow layout="below" onClick={() => void look(draft || "What am I looking at, and what should I do next?")}>
          Look at my screen
        </DeckRow>
        <DeckRow
          layout="below"
          disabled={streaming}
          onClick={() => {
            if (speaking) {
              void stopTalking();
              return;
            }
            if (!state.hearing.ptt_enabled) {
              setError("Push to talk is off. Turn it on under Voice in settings.");
              return;
            }
            void pushToTalk().catch((err) => setError(errorMessage(err, "Could not use the microphone.")));
          }}
        >
          {speaking ? "Stop talking" : micLabel === "Mic" ? "Push to talk" : micLabel}
        </DeckRow>
        {state.hearing.wake_enabled ? (
          <DeckRow
            layout="below"
            onClick={() =>
              void stopListening().then((result) => {
                if (result.hearing) {
                  setState((prev) => ({ ...prev, hearing: { ...prev.hearing, ...result.hearing } }));
                }
              })
            }
          >
            Stop listening
          </DeckRow>
        ) : null}
        {state.input.enabled ? (
          <DeckRow
            layout="below"
            onClick={() => {
              if (controlLive) {
                void stopControl();
                return;
              }
              void saveInput({ enabled: false }).then((result) => {
                if (result.input) {
                  setState((prev) => ({ ...prev, input: { ...defaultInput(), ...result.input } }));
                }
              });
            }}
          >
            {controlLive ? "Stop AI Control" : "AI game control: on — turn off"}
          </DeckRow>
        ) : (
          <DeckRow layout="below" onClick={() => openSettings()}>
            AI game control is off — open Settings
          </DeckRow>
        )}
        <DeckRow
          layout="below"
          onClick={() => {
            void newSession().then((result) => applyOpened(result));
          }}
        >
          New chat
        </DeckRow>
        <DeckRow layout="below" onClick={() => setChatsOpen(true)}>
          Chats
        </DeckRow>
        {state.suggestions.slice(0, 2).map((prompt) => (
          <DeckRow key={prompt} layout="below" onClick={() => void send(prompt)}>
            {prompt}
          </DeckRow>
        ))}
        <DeckRow layout="below" onClick={() => openSettings()}>
          Settings
        </DeckRow>
      </PanelSection>
      {chatsOpen ? (
        <ChatList
          sessions={state.sessions}
          currentId={state.current_session_id}
          activeKey={state.game?.game_key || ""}
          activeLabel={state.game?.name || "General"}
          onApply={applyOpened}
          onClose={() => setChatsOpen(false)}
        />
      ) : null}
      </div>
    </>
  );
}

function openSource(url: string) {
  const steam = (window as unknown as { SteamClient?: { System?: Record<string, unknown> } }).SteamClient;
  const system = steam?.System;
  const opener = system?.OpenInSystemBrowser || system?.OpenURLInClient;
  if (typeof opener === "function") {
    (opener as (target: string) => void).call(system, url);
    return;
  }
  window.open(url, "_blank", "noopener");
}

function Elapsed({ since }: { since: number }) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);
  const seconds = Math.floor(now / 1000 - since);
  if (seconds < 3) {
    return null;
  }
  return <span> · {seconds}s</span>;
}

function MessageBubble({ message, live }: { message: ChatMessage; live: boolean }) {
  const mine = message.role === "user";
  const waiting = live && !message.content;
  return (
    <PanelSectionRow>
      <div
        className="deckling-bubble"
        style={{
          width: "100%",
          wordBreak: "break-word",
          padding: "8px 10px",
          margin: "6px 0",
          borderRadius: "8px",
          fontSize: "16px",
          lineHeight: 1.4,
          background: mine ? "#1b3a4a" : "#15202b",
          borderLeft: mine ? "3px solid #7fd1c3" : "3px solid #8b9bb4",
        }}
      >
        <div style={{ opacity: 0.7, fontSize: "13px", marginBottom: "4px" }}>{mine ? "You" : "Deckling"}</div>
        {mine ? (
          <div style={{ whiteSpace: "pre-wrap" }}>{message.content}</div>
        ) : waiting ? (
          <div className="deckling-dots" aria-hidden="true">
            <span />
            <span />
            <span />
          </div>
        ) : (
          <div dangerouslySetInnerHTML={{ __html: renderMarkdown(message.content) }} />
        )}
        {live && message.status ? (
          <div style={{ opacity: 0.75, fontSize: "13px", marginTop: "6px" }}>
            {message.status}
            <Elapsed since={message.created_at} />
          </div>
        ) : null}
        {message.sources && message.sources.length > 0 ? (
          <div style={{ display: "flex", flexWrap: "wrap", gap: "6px", marginTop: "8px" }}>
            {message.sources.map((source) => (
              <button
                key={source.url}
                type="button"
                onClick={() => openSource(source.url)}
                style={{
                  fontSize: "13px",
                  padding: "4px 8px",
                  borderRadius: "999px",
                  border: "1px solid #7fd1c3",
                  background: "transparent",
                  color: "#7fd1c3",
                }}
              >
                {source.title || source.url}
              </button>
            ))}
          </div>
        ) : null}
      </div>
    </PanelSectionRow>
  );
}
