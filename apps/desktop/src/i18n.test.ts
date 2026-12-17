import { describe, expect, it } from "vitest";
import { evalV4Strings } from "./evalV4Strings";
import { translationCatalogs } from "./i18n";

function placeholders(message: string) {
  return (message.match(/\{\w+\}/g) ?? []).sort();
}

function checkCatalog(en: Record<string, string>, vi: Record<string, string>) {
  expect(Object.keys(vi).sort()).toEqual(Object.keys(en).sort());
  for (const [key, message] of Object.entries(en)) {
    expect(message.trim(), `English: ${key}`).not.toBe("");
    expect(vi[key].trim(), `Vietnamese: ${key}`).not.toBe("");
    expect(placeholders(vi[key]), `Placeholders: ${key}`).toEqual(placeholders(message));
  }
}

describe("desktop language catalogs", () => {
  it("keeps both shared UI catalogs complete, including placeholders", () => {
    const { en, vi } = translationCatalogs();
    checkCatalog(en, vi);
    expect(vi["import.openDropTitle"]).toBe("Mở");
  });

  it("keeps both Eval Lab catalogs complete, including placeholders", () => {
    checkCatalog(evalV4Strings("en"), evalV4Strings("vi"));
  });
});
