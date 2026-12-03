// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { describe, expect, it } from "vitest";

import {
  classifyGatewayError,
  gatewayErrorHumanMessage,
} from "@/lib/gateway-error";
import type { TFunction } from "i18next";

// P1-1：网关原始错误文本（常是 Python dict dump）要翻成一句人话 + 动作，
// 不能把 raw dump 当主文案。t 用桩：返回 key，方便断言归类结果。
const t = ((key: string) => key) as unknown as TFunction;

describe("classifyGatewayError", () => {
  it("classifies a 401 Python-dict dump as auth_invalid and extracts status/model", () => {
    const raw =
      "status_code: 401, model_name: gpt-6-astra, body: {'code': '', 'message': 'Invalid token'}";
    expect(classifyGatewayError(raw)).toEqual({
      kind: "auth_invalid",
      statusCode: 401,
      model: "gpt-6-astra",
    });
  });

  it("classifies 524/504 timeouts as timeout", () => {
    expect(classifyGatewayError("status_code: 524, body: timeout").kind).toBe("timeout");
    expect(classifyGatewayError("HTTP 504 Gateway Time-out").kind).toBe("timeout");
    expect(classifyGatewayError("request timed out after 30s").kind).toBe("timeout");
  });

  it("classifies model_not_found only on the model_not_found text, not a bare 503", () => {
    expect(
      classifyGatewayError("status_code: 503, body: {'error': {'code': 'model_not_found'}}").kind,
    ).toBe("model_not_found");
    // 裸 503 可能是上游整体不可用，不能断言成「没有该模型」。
    expect(classifyGatewayError("status_code: 503, body: service unavailable").kind).toBe(
      "unknown",
    );
  });

  it("classifies Cloudflare 502 and HTML 503 pages as bad_gateway", () => {
    expect(
      classifyGatewayError(
        "HTTP 502: body=<!DOCTYPE html><title>zeroshell.top | 502: Bad gateway</title>",
      ).kind,
    ).toBe("bad_gateway");
    expect(
      classifyGatewayError(
        "HTTP 503: body=<!DOCTYPE html><div id='cf-error-details'>503</div>",
      ).kind,
    ).toBe("bad_gateway");
  });

  it("classifies proxy TLS failures and network unreachable errors", () => {
    expect(
      classifyGatewayError(
        "请求异常: ConnectError: EndOfStream -> SSLEOFError: [SSL: UNEXPECTED_EOF_WHILE_READING] (via_proxy=system); model=doubao-seedream-5-5",
      ).kind,
    ).toBe("proxy_tls");
    expect(
      classifyGatewayError(
        "请求异常: ConnectError: EndOfStream -> SSLEOFError: [SSL: UNEXPECTED_EOF_WHILE_READING] (via_proxy=direct)",
      ).kind,
    ).toBe("network_unreachable");
    expect(
      classifyGatewayError(
        "请求异常: ConnectError: ConnectionRefusedError (via_proxy=direct)",
      ).kind,
    ).toBe("network_unreachable");
    expect(
      classifyGatewayError("无法连接网关（https://api.example.com/v1）：ConnectError").kind,
    ).toBe("network_unreachable");
  });

  it("classifies 429 as rate_limit, output retries as output_retries, and unknown text as unknown", () => {
    expect(classifyGatewayError("status_code: 429, body: too many requests").kind).toBe(
      "rate_limit",
    );
    expect(classifyGatewayError("Exceeded maximum output retries (3)").kind).toBe(
      "output_retries",
    );
    expect(classifyGatewayError("something went wrong").kind).toBe("unknown");
    expect(classifyGatewayError(null).kind).toBe("unknown");
    expect(classifyGatewayError("").kind).toBe("unknown");
  });
});

describe("gatewayErrorHumanMessage", () => {
  it("returns the human sentence key per kind and null when unknown", () => {
    expect(gatewayErrorHumanMessage("status_code: 401", t)).toBe(
      "common.gatewayErrors.authInvalid",
    );
    expect(gatewayErrorHumanMessage("status_code: 524", t)).toBe(
      "common.gatewayErrors.timeout",
    );
    expect(gatewayErrorHumanMessage("model_not_found", t)).toBe(
      "common.gatewayErrors.modelNotFound",
    );
    expect(gatewayErrorHumanMessage("Exceeded maximum output retries (3)", t)).toBe(
      "common.gatewayErrors.outputRetries",
    );
    expect(
      gatewayErrorHumanMessage(
        "HTTP 502: body=<!DOCTYPE html><title>zeroshell.top | 502: Bad gateway</title>",
        t,
      ),
    ).toBe("common.gatewayErrors.badGateway");
    expect(
      gatewayErrorHumanMessage(
        "请求异常: ConnectError: EndOfStream -> SSLEOFError (via_proxy=system)",
        t,
      ),
    ).toBe("common.gatewayErrors.proxyTls");
    expect(
      gatewayErrorHumanMessage("请求异常: ConnectError: ConnectionRefusedError", t),
    ).toBe("common.gatewayErrors.networkUnreachable");
    expect(gatewayErrorHumanMessage("unrelated failure", t)).toBeNull();
  });
});
