"use client";

import { useEffect, useRef, useState } from "react";
import Icon from "./Icon.js";
import { ProviderAttribution } from "./ProviderBrand.js";
import { SnapButton, useCameraDevice } from "./PhotoCapture.js";
import { renderMarkdownContent } from "../lib/helpers.js";
import { formatPlanDate, getWeekStartForDate } from "../../app/householdConfig.js";

const describeAction = (action, k) => {
  if (!action?.type) return null;
  const dates = (action.affected_dates || []).filter(Boolean);
  const dateText = dates.length === 0
    ? ""
    : dates.length === 1
      ? formatPlanDate(dates[0], { weekday: "short", day: "numeric", month: "short" })
      : `${formatPlanDate(dates[0], { day: "numeric", month: "short" })} – ${formatPlanDate(dates[dates.length - 1], { day: "numeric", month: "short" })}`;
  switch (action.type) {
    case "UPDATE_PLANNER":
      return { icon: "calendar", text: `Meal plan updated${dateText ? ` · ${dateText}` : ""}`, cta: "View plan", target: "planner", focus: action.focus_date || dates[0] };
    case "UPDATE_NUTRITION":
      return { icon: "chart", text: `${k.activeUser}’s diary updated`, cta: "Open diary", target: "analytics" };
    case "UPDATE_PANTRY":
      return { icon: "pantry", text: "Pantry updated", cta: "Open pantry", target: "groceries", groceryTab: "pantry" };
    case "UPDATE_GROCERY_CART":
      return { icon: "basket", text: "Shopping list updated", cta: "Open list", target: "groceries", groceryTab: "cart" };
    case "UPDATE_PROVIDER_CART": {
      const label = k.orderingProviders.find(provider => provider.id === action.provider)?.label;
      return { icon: "store", text: `${label ? `${label} cart` : "Grocery-app cart"} ready for your review`, cta: "Review", target: "groceries", groceryTab: "cart" };
    }
    case "CONFIRM_DESTRUCTIVE_ACTION":
      return { icon: "alert", text: "Waiting for your confirmation", cta: null };
    default:
      return null;
  }
};

// Each grocery app whose content a reply carries gets its own attribution,
// so Instamart's badge appears only on replies that used Instamart.
function ReplyAttribution({ sources, k }) {
  const providers = (sources || [])
    .map(id => k.orderingProviders.find(provider => provider.id === id))
    .filter(provider => provider?.attribution?.text);
  if (providers.length === 0) return null;
  return (
    <div className="reply-attribution">
      {providers.map(provider => <ProviderAttribution key={provider.id} provider={provider} />)}
    </div>
  );
}

function ChangeReceipt({ action, k, go }) {
  const info = describeAction(action, k);
  if (!info) return null;
  return (
    <div className="receipt">
      <Icon name={info.icon} size="sm" />
      <span>{info.text}</span>
      {info.cta && (
        <button
          type="button"
          onClick={() => {
            if (info.target === "planner" && info.focus) k.loadMealPlanWeek(getWeekStartForDate(info.focus), info.focus);
            go(info.target, info.groceryTab);
          }}
        >
          {info.cta}
        </button>
      )}
    </div>
  );
}

// Live agent steps (design system: ChatSteps). Every line is a real tool call
// reported by the server as it starts and ends; nothing here is timed.
const MAX_VISIBLE_STEPS = 4;
const SLOW_STEP_MS = 8000;

const formatDuration = (ms) => {
  const seconds = Math.max(1, Math.round((Number(ms) || 0) / 1000));
  return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
};

function StepList({ steps, now }) {
  return (
    <ol className="agent-steps">
      {steps.map(step => {
        if (step.state === "earlier") {
          return <li key={step.id} className="earlier"><span className="mk" /><span>{step.count} earlier steps</span></li>;
        }
        if (step.state === "now") {
          const elapsed = now && !step.thinking ? now - step.startedAt : 0;
          return (
            <li key={step.id} className="now" aria-hidden={step.thinking ? "true" : undefined}>
              <span className="mk" />
              <span>
                <span className="shine">{step.label}…</span>
                {elapsed > SLOW_STEP_MS && <em aria-hidden="true"> {formatDuration(elapsed)}</em>}
              </span>
            </li>
          );
        }
        return <li key={step.id} className={step.state}><span className="mk" /><span>{step.label}</span></li>;
      })}
    </ol>
  );
}

// While a turn runs: three dots until the first real step, then the step list.
function ChatWorking({ live }) {
  const steps = live?.steps || [];
  const running = steps.some(step => step.state === "now");
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    if (!running) return undefined;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [running]);

  if (steps.length === 0) {
    return <div className="bubble typing" aria-label="Kitch is working"><i /><i /><i /></div>;
  }
  // Between steps the model is working out what to do next.
  const lines = running ? steps : [...steps, { id: "thinking", label: "Thinking it over", state: "now", thinking: true }];
  const visible = lines.length > MAX_VISIBLE_STEPS
    ? [{ id: "earlier", state: "earlier", count: lines.length - (MAX_VISIBLE_STEPS - 1) }, ...lines.slice(-(MAX_VISIBLE_STEPS - 1))]
    : lines;
  return (
    <div className="bubble work" aria-busy="true" aria-label="Kitch is working">
      <StepList steps={visible} now={now} />
    </div>
  );
}

// After the reply: a quiet chip that opens the steps the turn took.
function StepsFold({ steps, elapsedMs }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="steps-fold">
      <button type="button" className="fold" aria-expanded={open} onClick={() => setOpen(value => !value)}>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" aria-hidden="true"><path d="m9 6 6 6-6 6" /></svg>
        {steps.length} {steps.length === 1 ? "step" : "steps"} · {formatDuration(elapsedMs)}
      </button>
      <div className="steps-panel" data-open={open ? "true" : "false"} inert={!open}>
        <div><StepList steps={steps} /></div>
      </div>
    </div>
  );
}

export function Composer({ k, inputRef, floating = false }) {
  const [focused, setFocused] = useState(false);
  const onCamera = useCameraDevice();
  const showPrompts = floating && focused && !k.hasStartedConversation && !k.chatInput.trim() && !k.pendingPhoto;

  useEffect(() => {
    const input = inputRef.current;
    if (!input) return;
    // Grow with what the person typed, never with a wrapping placeholder.
    input.style.height = "auto";
    if (k.chatInput) input.style.height = `${Math.min(input.scrollHeight, 140)}px`;
  }, [k.chatInput, inputRef]);

  return (
    <form
      className={`composer ${floating ? "floating" : "docked"}`}
      onSubmit={k.handleChatSubmit}
      onFocus={() => setFocused(true)}
      onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) setFocused(false); }}
    >
      {showPrompts && (
        <div className="prompt-row" aria-label="Suggestions">
          {k.quickPrompts.map(prompt => (
            <button key={prompt} type="button" onMouseDown={event => event.preventDefault()} onClick={() => k.setChatInput(prompt)}>{prompt}</button>
          ))}
        </div>
      )}
      {k.pendingPhoto && (
        <div className="attachment">
          <Icon name={k.pendingPhoto.source === "camera" ? "camera" : "image"} size="sm" />
          <span><strong>{k.pendingPhoto.source === "camera" ? "Photo ready" : k.pendingPhoto.file.name}</strong> Kitch will check whether it’s a meal or pantry photo.</span>
          <button type="button" className="icon-btn bare sm" aria-label="Remove photo" onClick={k.clearPendingPhoto}><Icon name="close" size="sm" /></button>
        </div>
      )}
      <div className="composer-row">
        {floating && (
          <button type="button" className="icon-btn bare composer-history" aria-label="Open conversation" onClick={() => k.setSmartDockExpanded(true)}>
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img src="/kitch-chef-hat.svg" alt="" width="24" height="24" />
            {k.hasStartedConversation && <i className="composer-dot" aria-hidden="true" />}
          </button>
        )}
        <label className="visually-hidden" htmlFor={floating ? "composer-floating" : "composer-docked"}>Message Kitch</label>
        <textarea
          id={floating ? "composer-floating" : "composer-docked"}
          ref={inputRef}
          rows={1}
          maxLength={4000}
          autoComplete="off"
          placeholder={k.pendingPhoto ? "Add a note about this photo…" : "Ask Kitch to plan, cook, shop or log a meal…"}
          value={k.chatInput}
          onChange={event => k.setChatInput(event.target.value)}
          onKeyDown={event => {
            if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault();
              event.currentTarget.form?.requestSubmit();
            }
          }}
        />
        {onCamera && (
          <SnapButton k={k} camera={false} className="icon-btn bare" title="Choose a photo">
            <Icon name="image" />
            <span className="visually-hidden">Choose a photo from your gallery</span>
          </SnapButton>
        )}
        <SnapButton k={k} camera={onCamera} className="icon-btn composer-camera" title={onCamera ? "Take a photo of your fridge or plate" : "Add a photo of your fridge or plate"}>
          <Icon name="camera" />
          <span className="visually-hidden">{onCamera ? "Take a photo with the camera" : "Add a photo"}</span>
        </SnapButton>
        <button type="submit" className="send" aria-label="Send" disabled={k.isChatTyping || (!k.chatInput.trim() && !k.pendingPhoto)}>
          <Icon name="send" />
        </button>
      </div>
    </form>
  );
}

export function ChatDrawer({ k, go, inputRef }) {
  const messagesRef = useRef(null);
  const open = k.smartDockExpanded;
  const onCamera = useCameraDevice();

  useEffect(() => {
    if (!open) return undefined;
    const frame = window.requestAnimationFrame(() => {
      const el = messagesRef.current;
      if (el) el.scrollTop = el.scrollHeight;
    });
    return () => window.cancelAnimationFrame(frame);
  }, [open, k.chatHistory.length, k.isChatTyping, k.liveChatSteps?.steps.length]);

  useEffect(() => {
    if (!open) return undefined;
    const onKey = (event) => { if (event.key === "Escape" && !k.confirmationDialog) k.setSmartDockExpanded(false); };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, k.confirmationDialog]);

  if (!open) return null;

  return (
    <>
      <div className="drawer-scrim" onClick={() => k.setSmartDockExpanded(false)} aria-hidden="true" />
      <aside className="drawer" aria-label="Conversation with Kitch">
        <header className="drawer-head">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src="/kitch-chef-hat.svg" alt="" width="30" height="30" />
          <div>
            <h2>Kitch</h2>
            <p>Plans and groceries are shared · logs go to {k.activeUser}</p>
          </div>
          <button type="button" className="icon-btn bare" aria-label="Close conversation" onClick={() => k.setSmartDockExpanded(false)}><Icon name="close" /></button>
        </header>

        <div className="messages" ref={messagesRef} onScroll={k.handleChatScroll} aria-live="polite">
          {k.hasOlderChatMessages && (
            <button type="button" className="btn quiet sm older" onClick={k.revealEarlierMessages}>Show earlier messages</button>
          )}
          {k.chatHistory.length === 0 && (
            <div className="drawer-empty">
              <p>Ask in your own words. Kitch can plan dated meals, write a recipe from what you have, update the pantry from a fridge photo, build the shopping list, or log what you ate.</p>
              <div className="drawer-snaps" aria-label="Photo shortcuts">
                <SnapButton k={k} kind="pantry" className="drawer-snap">
                  <span className="tile sage"><Icon name="camera" /></span>
                  <span className="drawer-snap-text"><strong>{onCamera ? "Snap your fridge" : "Add a fridge photo"}</strong><small>Fills the pantry</small></span>
                </SnapButton>
                <SnapButton k={k} kind="meal" className="drawer-snap">
                  <span className="tile turmeric"><Icon name="camera" /></span>
                  <span className="drawer-snap-text"><strong>{onCamera ? "Snap your plate" : "Add a plate photo"}</strong><small>Logs the meal</small></span>
                </SnapButton>
              </div>
              <div className="drawer-prompts">
                {k.quickPrompts.map(prompt => (
                  <button key={prompt} type="button" onClick={() => { k.setChatInput(prompt); inputRef.current?.focus(); }}>{prompt}</button>
                ))}
              </div>
            </div>
          )}
          {k.visibleChatMessages.map((message, index) => (
            <div key={`${k.visibleChatStartIndex + index}-${message.sender}-${message.time}`} className={`msg ${message.sender}`}>
              <div className="bubble prose">
                {message.sender === "agent" && message.steps?.length > 0 && (
                  <StepsFold steps={message.steps} elapsedMs={message.stepsElapsedMs} />
                )}
                {renderMarkdownContent(message.text)}
              </div>
              {message.sender === "agent" && message.action && <ChangeReceipt action={message.action} k={k} go={go} />}
              {message.sender === "agent" && <ReplyAttribution sources={message.providerSources} k={k} />}
              <time>{message.time}</time>
            </div>
          ))}
          {k.isChatTyping && k.liveChatSteps && (
            <div className="msg agent">
              <ChatWorking live={k.liveChatSteps} />
            </div>
          )}
        </div>

        <Composer k={k} inputRef={inputRef} />
      </aside>
    </>
  );
}
