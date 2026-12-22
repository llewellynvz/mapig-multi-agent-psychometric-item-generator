"use client";

import { FormEvent, useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { KeyRound } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SETUP_STATUS_URL, SETUP_URL } from "@/lib/api";

type Provider = "claude" | "openai" | "perplexity" | "openalex";
type Mode = "local" | "paid";
type Route = "anthropic" | "openrouter";
type Slot = "main" | "validator";

export interface SetupStatus {
  running_mode: "local" | "paid" | "mock";
  saved_mode: Mode;
  claude_route: Route;
  keys: Record<Provider, { found: boolean; from_system: boolean }>;
  models?: Record<Slot, { value: string; choices: string[]; from_system: boolean }>;
  fixed_models?: Record<string, string>;
  ollama_running: boolean;
  ollama_missing_models: string[];
  local_problem: string | null;
  env_path: string;
  restart_needed: boolean;
  needs_setup: boolean;
}

const KEY_FIELDS: { provider: Provider; label: string; hint: string }[] = [
  { provider: "claude", label: "Claude key", hint: "Required. From Anthropic or OpenRouter, as chosen above." },
  { provider: "openai", label: "OpenAI key", hint: "Required. Used for text comparisons (embeddings) and some checks." },
  { provider: "perplexity", label: "Perplexity key", hint: "Optional. Without it, MAPIG searches OpenAlex for free." },
  { provider: "openalex", label: "OpenAlex key", hint: "Optional. Raises OpenAlex's free request limit." },
];
const NO_KEYS: Record<Provider, string> = { claude: "", openai: "", perplexity: "", openalex: "" };
const MODEL_FIELDS: { slot: Slot; label: string }[] = [
  { slot: "main", label: "Main Claude model (writing, reviewing, first check, search queries)" },
  { slot: "validator", label: "Claude model for check retries and the evaluation judge" },
];
const UNTESTED = "Not yet run with MAPIG. It may fail, cost more (thinking is always on) or give results that differ from the paper.";
const OFF_LIST = "Not on MAPIG's list. The provider may have retired this model.";
const RUNNING: Record<SetupStatus["running_mode"], string> = {
  local: "Local models through Ollama",
  paid: "Paid APIs",
  mock: "Sample output only (mock mode)",
};
const SAVED = "Saved. Stop MAPIG with Ctrl+C and start it again with python run_dev.py.";
const WAITING = "Changes were saved. Stop MAPIG with Ctrl+C and start it again with python run_dev.py.";
const SETUP_STATUS_KEY = ["setup-status"];

async function fetchStatus(): Promise<SetupStatus | null> {
  const res = await fetch(SETUP_STATUS_URL);
  if (res.status >= 400 && res.status < 500) return null;
  if (!res.ok) throw new Error("Setup status failed");
  return res.json();
}

export function SetupDialog() {
  const queryClient = useQueryClient();
  const dialogRef = useRef<HTMLDialogElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const seeded = useRef(false);
  const { data: status } = useQuery({
    queryKey: SETUP_STATUS_KEY,
    queryFn: fetchStatus,
    retry: 60,
    retryDelay: 1000,
    refetchOnWindowFocus: false,
  });
  const [mode, setMode] = useState<Mode>("local");
  const [route, setRoute] = useState<Route>("anthropic");
  const [keys, setKeys] = useState(NO_KEYS);
  const [models, setModels] = useState<Partial<Record<Slot, string>>>({});
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!status || seeded.current) return;
    seeded.current = true;
    setMode(status.saved_mode);
    setRoute(status.claude_route);
    if (status.needs_setup && !status.restart_needed && !dialogRef.current?.open) {
      dialogRef.current?.showModal();
    }
  }, [status]);

  function openDialog() {
    setMessage(null);
    queryClient.invalidateQueries({ queryKey: SETUP_STATUS_KEY });
    dialogRef.current?.showModal();
  }

  async function save(event: FormEvent) {
    event.preventDefault();
    setSaving(true);
    setMessage(null);
    try {
      const res = await fetch(SETUP_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(mode === "paid" ? { mode, claude_route: route, keys, models } : { mode, keys: NO_KEYS }),
      });
      const data = await res.json().catch(() => ({}));
      if (res.ok) {
        setKeys(NO_KEYS);
        setModels({});
        setMessage({ ok: true, text: data.note ? `${SAVED} ${data.note}` : SAVED });
        queryClient.invalidateQueries({ queryKey: SETUP_STATUS_KEY });
      } else {
        setMessage({ ok: false, text: typeof data.detail === "string" ? data.detail : "Saving failed." });
      }
    } catch {
      setMessage({ ok: false, text: "MAPIG's backend is not reachable." });
    } finally {
      setSaving(false);
    }
  }

  const radio = "h-4 w-4 accent-[#008da1]";
  const statusModels = status?.models;
  return (
    <>
      {status && (
        <Button
          ref={buttonRef}
          variant="ghost"
          className="gap-2 text-white hover:bg-accent hover:text-white"
          onClick={openDialog}
        >
          <KeyRound className="h-4 w-4" />
          API &amp; models
        </Button>
      )}
      <dialog
        ref={dialogRef}
        aria-labelledby="setup-title"
        onClose={() => buttonRef.current?.focus()}
        className="w-[min(40rem,92vw)] rounded-2xl border border-border bg-background p-0 text-foreground shadow-xl backdrop:bg-black/60"
      >
        {status && (
          <form onSubmit={save} className="space-y-5 p-6">
            <div className="space-y-1">
              <h2 id="setup-title" className="text-lg font-semibold">API &amp; models</h2>
              <p className="text-sm text-muted-foreground">Running now: {RUNNING[status.running_mode]}</p>
            </div>

            {status.local_problem && (
              <p role="alert" className="rounded-xl border border-destructive/50 p-3 text-sm">
                {status.local_problem} Fix this or switch to paid APIs, then restart MAPIG.
              </p>
            )}
            {status.restart_needed && !message && (
              <p className="rounded-xl border border-border p-3 text-sm">{WAITING}</p>
            )}

            <fieldset className="space-y-2">
              <legend className="mb-1 text-sm font-medium">Run MAPIG with</legend>
              <label className="flex items-center gap-2 text-sm">
                <input type="radio" name="mode" className={radio} checked={mode === "local"} onChange={() => setMode("local")} />
                Local models on this computer (free, needs Ollama)
              </label>
              <label className="flex items-center gap-2 text-sm">
                <input type="radio" name="mode" className={radio} checked={mode === "paid"} onChange={() => setMode("paid")} />
                Paid APIs (needs a Claude key and an OpenAI key)
              </label>
            </fieldset>

            {mode === "local" ? (
              <p className="text-sm text-muted-foreground">
                Ollama: {status.ollama_running ? "running" : "not running"}
                {status.ollama_missing_models.length > 0 && `. Missing models: ${status.ollama_missing_models.join(", ")}`}
                . See the README section on local mode.
              </p>
            ) : (
              <>
                <fieldset className="space-y-2">
                  <legend className="mb-1 text-sm font-medium">Claude through</legend>
                  <label className="flex items-center gap-2 text-sm">
                    <input type="radio" name="route" className={radio} checked={route === "anthropic"} onChange={() => setRoute("anthropic")} />
                    Anthropic
                  </label>
                  <label className="flex items-center gap-2 text-sm">
                    <input type="radio" name="route" className={radio} checked={route === "openrouter"} onChange={() => setRoute("openrouter")} />
                    OpenRouter
                  </label>
                </fieldset>
                {KEY_FIELDS.map(({ provider, label, hint }) => {
                  const key = status.keys[provider];
                  return (
                    <div key={provider} className="space-y-1">
                      <Label htmlFor={`setup-${provider}`}>
                        {label} ({key.from_system ? "set in your system settings" : key.found ? "saved" : "not set"})
                      </Label>
                      <Input
                        id={`setup-${provider}`}
                        type="password"
                        autoComplete="off"
                        data-1p-ignore
                        data-lpignore="true"
                        disabled={key.from_system}
                        placeholder={key.found ? "Leave empty to keep the saved key" : ""}
                        value={keys[provider]}
                        onChange={(e) => setKeys({ ...keys, [provider]: e.target.value.trim() })}
                      />
                      <p className="text-xs text-muted-foreground">{hint}</p>
                    </div>
                  );
                })}
                {statusModels && MODEL_FIELDS.map(({ slot, label }) => {
                  const model = statusModels[slot];
                  const chosen = models[slot] ?? model.value;
                  return (
                    <div key={slot} className="space-y-1">
                      <Label htmlFor={`setup-model-${slot}`}>
                        {label}{model.from_system && " (set in your system settings)"}
                      </Label>
                      <select
                        id={`setup-model-${slot}`}
                        value={chosen}
                        disabled={model.from_system}
                        onChange={(e) => {
                          const { [slot]: _, ...rest } = models;
                          setModels(e.target.value === model.value ? rest : { ...rest, [slot]: e.target.value });
                        }}
                        className="flex h-9 w-full items-center rounded-2xl border bg-background px-3 py-1.5 text-sm focus:border-accent focus:outline-none focus:ring-2 focus:ring-accent focus:ring-offset-2"
                      >
                        {!model.choices.includes(model.value) && (
                          <option value={model.value}>{model.value} (current, not on the list)</option>
                        )}
                        {model.choices.map((name, i) => (
                          <option key={name} value={name}>
                            {i === 0 ? name : `${name} (untested)`}
                          </option>
                        ))}
                      </select>
                      {model.choices.indexOf(chosen) !== 0 && (
                        <p className="text-xs text-destructive">{model.choices.includes(chosen) ? UNTESTED : OFF_LIST}</p>
                      )}
                    </div>
                  );
                })}
                {status.fixed_models && <p className="text-xs text-muted-foreground">
                  Also used, change them in the settings file: helpers {status.fixed_models.AUX_OPENAI_MODEL}, GPT critics{" "}
                  {status.fixed_models.CHATGPT_CRITIC_MODEL}, text comparisons {status.fixed_models.EMBEDDING_MODEL}.
                </p>}
              </>
            )}

            <p className="break-all text-xs text-muted-foreground">Settings file: {status.env_path}</p>
            {message && (
              <p role="status" className={message.ok ? "text-sm" : "text-sm text-destructive"}>
                {message.text}
              </p>
            )}
            <div className="flex justify-end gap-2">
              <Button type="button" variant="outline" onClick={() => dialogRef.current?.close()}>
                Close
              </Button>
              <Button type="submit" disabled={saving}>
                {saving ? "Saving…" : "Save"}
              </Button>
            </div>
          </form>
        )}
      </dialog>
    </>
  );
}
