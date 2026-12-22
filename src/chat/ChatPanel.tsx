import { addEventListener, removeEventListener, toaster } from "@decky/api";
import { ButtonItem, Focusable, Navigation, PanelSection, PanelSectionRow, TextField } from "@decky/ui";
import { useEffect, useRef, useState } from "react";
import {
  cancelChat,
  getState,
  lookAtScreen,
  newSession,
  pushToTalk,
  sendMessage,
  setHearingActivity,
  stopSpeaking,
} from "../api";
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
  const [draft, setDraft] = useState("");
  const [error, setError] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [loading, setLoading] = useState(true);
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
    bottomRef.current?.scrollIntoView({ block: "nearest" });
  }, [state.messages, streaming]);

  useEffect(() => {
    if (!streaming) {
      setCapturing(false);
    }
  }, [streaming]);

  const controlLive = Boolean(state.input.active || state.input.loop_running);
  const liveControlBanner = controlLive
    ? inputBanner(state.input) || "AI is controlling the game — Stop AI Control"
    : "";
  const deviceError =
    state.input.enabled && state.input.available === false ? state.input.device_error || "" : "";

  useEffect(() => {
    return mountControlOverlay(controlLive ? liveControlBanner || "AI is controlling the game" : "", () => {
      void stopControl();
    });
  }, [controlLive, liveControlBanner]);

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

  return (
    <>
      <style>{`
        .deckling-qam { font-size: 16px; line-height: 1.45; }
        .deckling-game { opacity: 0.72; font-size: 14px; }
        .deckling-status { opacity: 0.82; font-size: 15px; }
        .deckling-error { color: #f2b8b5; white-space: pre-wrap; }
        .deckling-empty { opacity: 0.7; }
        .deckling-banner.control {
          display: block;
          padding: 10px 12px;
          border-radius: 8px;
          font-size: 16px;
          font-weight: 600;
          background: #9b1c1c;
          color: #fff;
        }
        .deckling-source {
          font-size: 13px;
          padding: 4px 8px;
          border-radius: 999px;
          border: 1px solid #7fd1c3;
          background: transparent;
          color: #7fd1c3;
        }
        .deckling-source.gpfocus,
        .deckling-source:focus {
          outline: 2px solid #fff;
          outline-offset: 2px;
        }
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
        <PanelSection>
          {liveControlBanner ? (
            <ButtonItem layout="below" onClick={() => void stopControl()}>
              <span className="deckling-banner control">{liveControlBanner}</span>
            </ButtonItem>
          ) : null}
          {capturing ? (
            <PanelSectionRow>
              <div className="deckling-status">Taking photo</div>
            </PanelSectionRow>
          ) : null}
          {!capturing && streaming ? (
            <PanelSectionRow>
              <div className="deckling-status">Working…</div>
            </PanelSectionRow>
          ) : null}
          {switchNote ? (
            <PanelSectionRow>
              <div className="deckling-status">{switchNote}</div>
            </PanelSectionRow>
          ) : null}
          {deviceError ? (
            <PanelSectionRow>
              <div className="deckling-error">{deviceError}</div>
            </PanelSectionRow>
          ) : null}
          {state.game?.name ? (
            <PanelSectionRow>
              <div className="deckling-game">{state.game.name}</div>
            </PanelSectionRow>
          ) : null}

          {loading ? (
            <PanelSectionRow>
              <div className="deckling-status">Loading…</div>
            </PanelSectionRow>
          ) : null}
          {state.providers.length === 0 && !loading ? (
            <ButtonItem layout="below" onClick={() => openSettings()}>
              Add a provider in Settings
            </ButtonItem>
          ) : null}

          {state.messages.length === 0 && !loading ? (
            <PanelSectionRow>
              <div className="deckling-empty">
                {state.providers.length === 0 ? "Add a provider to start." : "Ask, look, or talk."}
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
              <div className="deckling-error">{error}</div>
            </PanelSectionRow>
          ) : null}
          {suggestions.map((id) => (
            <ButtonItem key={id} layout="below" onClick={() => void look(draft, id)}>
              {`Switch to ${id}`}
            </ButtonItem>
          ))}

          {streaming ? (
            <ButtonItem layout="below" onClick={() => void stop()}>
              Stop
            </ButtonItem>
          ) : null}
          <PanelSectionRow>
            <TextField
              key="chat-ask"
              label="Ask"
              value={draft}
              disabled={streaming}
              onChange={(event) => setDraft(fieldValue(event))}
            />
          </PanelSectionRow>
          {streaming ? null : (
            <ButtonItem layout="below" disabled={!providerId} onClick={() => void send()}>
              Send
            </ButtonItem>
          )}
          <ButtonItem layout="below" onClick={() => void look(draft || "What am I looking at, and what should I do next?")}>
            Look at my screen
          </ButtonItem>
          <ButtonItem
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
          </ButtonItem>
          <ButtonItem
            layout="below"
            onClick={() => {
              void newSession().then((result) => applyOpened(result));
            }}
          >
            New chat
          </ButtonItem>
          <ButtonItem layout="below" onClick={() => setChatsOpen(true)}>
            Chats
          </ButtonItem>
          <ButtonItem layout="below" onClick={() => openSettings()}>
            Settings
          </ButtonItem>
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
          padding: "10px 12px",
          margin: "8px 0",
          borderRadius: "8px",
          fontSize: "16px",
          lineHeight: 1.45,
          background: mine ? "#1b3a4a" : "#15202b",
        }}
      >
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
              <Focusable
                key={source.url}
                className="deckling-source"
                focusClassName="gpfocus"
                onActivate={() => openSource(source.url)}
                onOKButton={() => openSource(source.url)}
                onClick={() => openSource(source.url)}
              >
                {source.title || source.url}
              </Focusable>
            ))}
          </div>
        ) : null}
      </div>
    </PanelSectionRow>
  );
}
