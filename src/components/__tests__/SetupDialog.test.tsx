import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SetupDialog, SetupStatus } from "@/components/SetupDialog";

const KEY = "sk-proj-fake0002openai";

function status(overrides: Partial<SetupStatus> = {}): SetupStatus {
  return {
    running_mode: "mock",
    saved_mode: "paid",
    claude_route: "anthropic",
    keys: {
      claude: { found: true, from_system: false },
      openai: { found: false, from_system: false },
      perplexity: { found: false, from_system: true },
      openalex: { found: false, from_system: false },
    },
    models: {
      main: { value: "claude-sonnet-4-6", choices: ["claude-sonnet-4-6", "claude-sonnet-5-5"], from_system: false },
      validator: { value: "claude-opus-4-6", choices: ["claude-opus-4-6", "claude-opus-5-5"], from_system: false },
    },
    fixed_models: { AUX_OPENAI_MODEL: "gpt-5.4-mini", CHATGPT_CRITIC_MODEL: "gpt-5.2", EMBEDDING_MODEL: "text-embedding-3-large" },
    ollama_running: false,
    ollama_missing_models: [],
    local_problem: null,
    env_path: "C:\\mapig\\.env",
    restart_needed: false,
    needs_setup: true,
    ...overrides,
  };
}

const json = (body: unknown, code = 200) => new Response(JSON.stringify(body), { status: code });
const dialog = () => document.querySelector("dialog") as HTMLDialogElement;
const setupButton = () => screen.findByRole("button", { name: /API & models/ });

function mockFetch(...replies: (Response | Error)[]) {
  const fetchMock = vi.fn();
  replies.forEach((r) => (r instanceof Error ? fetchMock.mockRejectedValueOnce(r) : fetchMock.mockResolvedValueOnce(r)));
  fetchMock.mockImplementation(async () => json(status({ restart_needed: true })));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function renderDialog() {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <SetupDialog />
    </QueryClientProvider>
  );
}

afterEach(() => vi.unstubAllGlobals());

describe("SetupDialog", () => {
  it("shows nothing when the backend has no setup endpoint", async () => {
    const fetchMock = mockFetch(new Response("", { status: 404 }));
    renderDialog();
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    await new Promise((r) => setTimeout(r, 1500));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: /API & models/ })).not.toBeInTheDocument();
    expect(dialog().open).toBe(false);
  });

  it("opens by itself when MAPIG is not set up", async () => {
    mockFetch(json(status()));
    renderDialog();
    await waitFor(() => expect(dialog().open).toBe(true));
    expect(screen.getByText(/Sample output only \(mock mode\)/)).toBeInTheDocument();
  });

  it("stays closed when MAPIG is set up", async () => {
    mockFetch(json(status({ needs_setup: false, running_mode: "paid" })));
    renderDialog();
    await setupButton();
    expect(dialog().open).toBe(false);
  });

  it("stays closed while a saved change waits for a restart, and says so when opened", async () => {
    mockFetch(json(status({ restart_needed: true })));
    const user = userEvent.setup();
    renderDialog();
    await user.click(await setupButton());
    expect(dialog().open).toBe(true);
    expect(screen.getByText(/Changes were saved\. Stop MAPIG/)).toBeInTheDocument();
  });

  it("tries again when the backend is not up yet", async () => {
    mockFetch(new TypeError("Failed to fetch"), json(status({ needs_setup: false })));
    renderDialog();
    expect(await screen.findByRole("button", { name: /API & models/ }, { timeout: 3000 })).toBeInTheDocument();
  });

  it("returns focus to the button when closed", async () => {
    mockFetch(json(status({ needs_setup: false })));
    const user = userEvent.setup();
    renderDialog();
    const button = await setupButton();
    await user.click(button);
    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(dialog().open).toBe(false);
    expect(document.activeElement).toBe(button);
  });

  it("keeps the user's choice when the status reloads", async () => {
    const fetchMock = mockFetch(json(status({ needs_setup: false })));
    fetchMock.mockImplementation(async () => {
      await new Promise((r) => setTimeout(r, 50));
      return json(status({ needs_setup: false, env_path: "C:\\reloaded\\.env" }));
    });
    const user = userEvent.setup();
    renderDialog();
    await user.click(await setupButton());
    await user.click(screen.getByLabelText(/Local models on this computer/));
    await screen.findByText(/C:\\reloaded/);
    expect(screen.getByLabelText(/Local models on this computer/)).toBeChecked();
  });

  it("explains a local mode problem and asks for a restart", async () => {
    mockFetch(json(status({ local_problem: "Local mode: Ollama has no model 'x'.", running_mode: "local" })));
    renderDialog();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Local mode: Ollama has no model 'x'. Fix this or switch to paid APIs, then restart MAPIG."
    );
  });

  it("saves only the chosen fields, clears the key and asks for a restart", async () => {
    const fetchMock = mockFetch(json(status()), json({ saved: ["OPENAI_API_KEY"], restart_needed: true, note: null }));
    const user = userEvent.setup();
    renderDialog();
    await waitFor(() => expect(dialog().open).toBe(true));
    expect(screen.getByLabelText(/^Perplexity key \(/)).toBeDisabled();
    await user.type(screen.getByLabelText(/^OpenAI key \(/), KEY);
    await user.click(screen.getByLabelText("OpenRouter"));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await screen.findByText(/^Saved\. Stop MAPIG with Ctrl\+C/);
    const [, init] = fetchMock.mock.calls[1];
    expect(JSON.parse(init.body)).toEqual({
      mode: "paid",
      claude_route: "openrouter",
      keys: { claude: "", openai: KEY, perplexity: "", openalex: "" },
      models: {},
    });
    expect(screen.getByLabelText(/^OpenAI key \(/)).toHaveValue("");
    expect(document.body.innerHTML).not.toContain(KEY);
  });

  it("saves local mode without a Claude route and shows the server's note", async () => {
    const fetchMock = mockFetch(
      json(status({ saved_mode: "local", ollama_running: true, ollama_missing_models: ["embeddinggemma"] })),
      json({ saved: ["LOCAL_LLM_BASE_URL"], restart_needed: true, note: "A note." })
    );
    const user = userEvent.setup();
    renderDialog();
    await waitFor(() => expect(dialog().open).toBe(true));
    expect(screen.getByText(/Ollama: running\. Missing models: embeddinggemma/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(/A note\.$/)).toBeInTheDocument();
    const [, init] = fetchMock.mock.calls[1];
    expect(JSON.parse(init.body)).toEqual({ mode: "local", keys: { claude: "", openai: "", perplexity: "", openalex: "" } });
  });

  it("does not send keys typed in the paid view when local mode is saved", async () => {
    const fetchMock = mockFetch(json(status()), json({ saved: ["LOCAL_LLM_BASE_URL"], restart_needed: true, note: null }));
    const user = userEvent.setup();
    renderDialog();
    await waitFor(() => expect(dialog().open).toBe(true));
    await user.type(screen.getByLabelText(/^OpenAI key \(/), KEY);
    await user.click(screen.getByLabelText(/Local models on this computer/));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await screen.findByText(/^Saved\./);
    expect(fetchMock.mock.calls[1][1].body).not.toContain(KEY);
  });

  it("sends only a changed model and warns about an untested one", async () => {
    const fetchMock = mockFetch(json(status()), json({ saved: ["CLAUDE_MAIN_MODEL"], restart_needed: true, note: null }));
    const user = userEvent.setup();
    renderDialog();
    await waitFor(() => expect(dialog().open).toBe(true));
    expect(screen.queryByText(/Not yet run with MAPIG/)).not.toBeInTheDocument();
    expect(screen.getByText(/helpers gpt-5\.4-mini, GPT critics gpt-5\.2, text comparisons text-embedding-3-large/)).toBeInTheDocument();
    await user.selectOptions(screen.getByLabelText(/^Main Claude model/), "claude-sonnet-5-5");
    expect(screen.getByText(/Not yet run with MAPIG/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save" }));
    await screen.findByText(/^Saved\./);
    expect(JSON.parse(fetchMock.mock.calls[1][1].body).models).toEqual({ main: "claude-sonnet-5-5" });
  });

  it("sends each changed model under its own setting", async () => {
    const fetchMock = mockFetch(json(status()), json({ saved: [], restart_needed: true, note: null }));
    const user = userEvent.setup();
    renderDialog();
    await waitFor(() => expect(dialog().open).toBe(true));
    await user.selectOptions(screen.getByLabelText(/^Main Claude model/), "claude-sonnet-5-5");
    await user.selectOptions(screen.getByLabelText(/^Claude model for check retries/), "claude-opus-5-5");
    expect(screen.getAllByText(/Not yet run with MAPIG/)).toHaveLength(2);
    await user.click(screen.getByRole("button", { name: "Save" }));
    await screen.findByText(/^Saved\./);
    expect(JSON.parse(fetchMock.mock.calls[1][1].body).models).toEqual({ main: "claude-sonnet-5-5", validator: "claude-opus-5-5" });
  });

  it("still opens when an older backend sends no model fields", async () => {
    const { models: _models, fixed_models: _fixed, ...old } = status();
    mockFetch(json(old));
    renderDialog();
    await waitFor(() => expect(dialog().open).toBe(true));
    expect(screen.getByLabelText(/^OpenAI key \(/)).toBeInTheDocument();
    expect(screen.queryByLabelText(/^Main Claude model/)).not.toBeInTheDocument();
  });

  it("stops sending a model that was changed back", async () => {
    const fetchMock = mockFetch(json(status()), json({ saved: [], restart_needed: true, note: null }));
    const user = userEvent.setup();
    renderDialog();
    await waitFor(() => expect(dialog().open).toBe(true));
    const main = screen.getByLabelText(/^Main Claude model/);
    await user.selectOptions(main, "claude-sonnet-5-5");
    await user.selectOptions(main, "claude-sonnet-4-6");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await screen.findByText(/^Saved\./);
    expect(JSON.parse(fetchMock.mock.calls[1][1].body).models).toEqual({});
  });

  it("keeps a model that is not on the list and locks one set in the system", async () => {
    const base = status().models!;
    mockFetch(json(status({ models: {
      main: { ...base.main, value: "claude-sonnet-4-5" },
      validator: { ...base.validator, from_system: true },
    } })));
    renderDialog();
    await waitFor(() => expect(dialog().open).toBe(true));
    expect(screen.getByLabelText(/^Main Claude model/)).toHaveValue("claude-sonnet-4-5");
    expect(screen.getByRole("option", { name: "claude-sonnet-4-5 (current, not on the list)" })).toBeInTheDocument();
    expect(screen.getByText(/The provider may have retired this model/)).toBeInTheDocument();
    expect(screen.getByLabelText(/^Claude model for check retries.*\(set in your system settings\)$/)).toBeDisabled();
  });

  it("shows the server's reason when saving fails", async () => {
    mockFetch(json(status()), json({ detail: "Paid mode needs a key for openai." }, 400));
    const user = userEvent.setup();
    renderDialog();
    await waitFor(() => expect(dialog().open).toBe(true));
    await user.type(screen.getByLabelText(/^Claude key \(/), "sk-ant-typed");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Paid mode needs a key for openai.")).toBeInTheDocument();
    expect(screen.getByLabelText(/^Claude key \(/)).toHaveValue("sk-ant-typed");
  });
});
