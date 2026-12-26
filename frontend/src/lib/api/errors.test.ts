import { describe, expect, it } from "vitest";
import { errorMessage } from "./errors";

describe("errorMessage", () => {
  it("uses a string detail from the shared Error schema", () => {
    expect(errorMessage({ detail: "Trace not found" }, 404)).toBe(
      "Trace not found",
    );
  });

  it("summarises a FastAPI 422 list of validation errors", () => {
    const body = {
      detail: [
        {
          loc: ["query", "page_size"],
          msg: "Input should be less than or equal to 100",
          type: "less_than_equal",
        },
        { loc: ["query", "status"], msg: "Input should be 'ok'", type: "enum" },
      ],
    };
    expect(errorMessage(body, 422)).toBe(
      "Invalid request: page_size: Input should be less than or equal to 100; status: Input should be 'ok'",
    );
  });

  it.each([
    ["no body", undefined],
    ["null", null],
    ["a plain string body", "Bad Gateway"],
    ["no detail key", { message: "boom" }],
    ["an empty string detail", { detail: "  " }],
    ["an object detail", { detail: { code: 7 } }],
    ["a number detail", { detail: 42 }],
    ["an empty list", { detail: [] }],
    ["a list without messages", { detail: [{ loc: ["body"] }, null, 3] }],
  ])("falls back to the status code for %s", (_label, body) => {
    expect(errorMessage(body, 502)).toBe("Request failed (502)");
  });
});
