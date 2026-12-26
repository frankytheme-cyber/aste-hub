import { describe, expect, it } from "vitest";
import { readApiJson } from "./api-json.js";

describe("readApiJson", () => {
  it("legge una risposta JSON valida", async () => {
    const response = new Response(JSON.stringify({ items: [], total: 0 }), {
      headers: { "content-type": "application/json; charset=utf-8" },
    });
    await expect(readApiJson(response)).resolves.toEqual({ items: [], total: 0 });
  });

  it("spiega quando il proxy non raggiunge il backend", async () => {
    const response = new Response("Internal Server Error", { status: 500 });
    await expect(readApiJson(response)).rejects.toThrow(/backend.*\.\/start\.sh/);
  });

  it("riconosce HTML al posto del JSON anche con HTTP 200", async () => {
    const response = new Response("<!doctype html>", {
      headers: { "content-type": "text/html" },
    });
    await expect(readApiJson(response)).rejects.toThrow(/contenuto non JSON/);
  });

  it("spiega un corpo JSON malformato", async () => {
    const response = new Response("invalid", {
      headers: { "content-type": "application/json" },
    });
    await expect(readApiJson(response)).rejects.toThrow(/JSON non valido/);
  });
});
