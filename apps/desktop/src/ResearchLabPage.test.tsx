import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { LanguageProvider } from "./i18n";
import { ResearchLabPage } from "./ResearchLabPage";
import { demoProject, simulate } from "./researchDemo";

const invoke = vi.hoisted(() => vi.fn());
vi.mock("@tauri-apps/api/core", () => ({ invoke }));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  invoke.mockReset();
});

function change(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}
function click(name: RegExp) {
  fireEvent.click(screen.getByRole("button", { name }));
}

it.each(["en", "vi"])("shows citations and hides execution for paper in %s", (language) => {
  vi.stubGlobal("localStorage", { getItem: () => language, setItem: vi.fn() });
  render(
    <LanguageProvider>
      <ResearchLabPage />
    </LanguageProvider>,
  );
  const vn = language === "vi";
  expect(
    screen.getByRole("heading", { name: vn ? "Phòng thí nghiệm nghiên cứu" : "Research Lab" }),
  ).toBeTruthy();
  expect(screen.getByText(/sample_parents/)).toBeTruthy();
  change(vn ? "Ví dụ" : "Example", "no-code");
  expect(screen.getByText(/4.2, Table 1/)).toBeTruthy();
  expect(screen.getByText(vn ? /không có mã thực thi/ : /no executable code/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: /^(Run|Chạy)/ })).toBeNull();
});

it("compares siblings with exact odds and preserves the chosen parent", () => {
  render(<ResearchLabPage />);
  click(/^Reset/);
  click(/^Run/);
  change("Mate-selection rule", "highest_score");
  click(/^Create branch/);
  click(/^Run/);
  expect(screen.getByText("Selected · B")).toBeTruthy();
  expect(screen.getByText("2/3")).toBeTruthy();
  const high = (screen.getByLabelText("Active branch") as HTMLSelectElement).value;
  change("Mate-selection rule", "uniform");
  click(/^Create branch/);
  click(/^Run/);
  expect(screen.getAllByText(/^main → branch-/)).toHaveLength(1);
  expect(screen.getAllByText("1/3")).toHaveLength(4);
  change("Compare to", high);
  const tables = screen.getAllByRole("table");
  expect(tables).toHaveLength(2);
  expect(within(tables[0]).getAllByRole("row")).toHaveLength(9);
  expect(screen.getByText("Selected · B")).toBeTruthy();
  change("Parent branch", high);
  change("Mate-selection rule", "uniform");
  click(/^Cancel/);
  expect((screen.getByLabelText("Mate-selection rule") as HTMLSelectElement).value).toBe("highest_score");
  click(/^Reopen/);
  expect((screen.getByLabelText("Active branch") as HTMLSelectElement).options).toHaveLength(3);
  click(/^Reset/);
  expect(screen.queryByRole("table")).toBeNull();
});

it("reopens a CLI project and sends the stored revision to the workspace", async () => {
  const p = { ...demoProject("m2n2"), revision: 4, id: "study" };
  invoke
    .mockResolvedValueOnce({ missing: true })
    .mockResolvedValueOnce(p)
    .mockResolvedValueOnce({
      revision: 5,
      run: { branch_id: "main", stale: false, result: simulate("complementarity") },
    });
  render(<ResearchLabPage ready />);
  await screen.findByText("Workspace · m2n2");
  change("Project ID", "study");
  click(/^Reopen/);
  await screen.findByText("Workspace · study");
  click(/^Run/);
  await screen.findAllByText("2/3");
  expect(invoke).toHaveBeenLastCalledWith("research_map", {
    project: "study",
    request: { action: "run", branch: "main", revision: 4, key: expect.any(String) },
  });
});
