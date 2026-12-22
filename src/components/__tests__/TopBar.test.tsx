import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TopBar } from "@/components/TopBar";

function renderWithHealth(health: object, code = 200) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      url.endsWith("/healthz")
        ? new Response(JSON.stringify(health), { status: code })
        : new Response("", { status: 404 })
    )
  );
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TopBar />
    </QueryClientProvider>
  );
}

afterEach(() => vi.unstubAllGlobals());

describe("TopBar mode tag", () => {
  it.each([
    [{ status: "ok", mode: "claude" }, "Paid APIs"],
    [{ status: "ok", mode: "claude", local_model: "gemma4-e2b-mapig", local_models: [] }, "Local models (free)"],
    [{ status: "ok", mode: "mock" }, "Sample output"],
  ])("shows the mode MAPIG runs in", async (health, label) => {
    renderWithHealth(health);
    expect(await screen.findByText(label)).toBeInTheDocument();
  });

  it("says offline when the backend does not answer", async () => {
    renderWithHealth({}, 500);
    expect(await screen.findByText("Offline", {}, { timeout: 4000 })).toBeInTheDocument();
  });
});
