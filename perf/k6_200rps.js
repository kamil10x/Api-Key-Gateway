import http from "k6/http";
import { check } from "k6";
import exec from "k6/execution";
import { Counter } from "k6/metrics";

const BASE_URL = __ENV.BASE_URL || "http://nginx:80";
const TARGET_PATH = __ENV.TARGET_PATH || "/v1/quote";
const API_KEY = __ENV.API_KEY || "";
const RATE = Number(__ENV.RATE || 200);
const WARMUP = __ENV.WARMUP || "10s";
const DURATION = __ENV.DURATION || "60s";

const status200 = new Counter("status_200");
const status429 = new Counter("status_429");
const status503 = new Counter("status_503");
const statusOther = new Counter("status_other");

export const options = {
  summaryTrendStats: ["avg", "med", "p(90)", "p(95)", "p(99)", "max"],
  scenarios: {
    warmup: {
      executor: "constant-arrival-rate",
      rate: RATE,
      timeUnit: "1s",
      duration: WARMUP,
      preAllocatedVUs: 100,
      maxVUs: 1000,
      tags: { phase: "warmup" },
    },
    measure: {
      executor: "constant-arrival-rate",
      startTime: WARMUP,
      rate: RATE,
      timeUnit: "1s",
      duration: DURATION,
      preAllocatedVUs: 100,
      maxVUs: 1000,
      tags: { phase: "measure" },
    },
  },
  thresholds: {
    "http_req_failed{phase:measure}": ["rate<0.01"],
    "http_req_duration{phase:measure}": ["max>=0"],
    "http_reqs{phase:measure}": ["count>=0"],
  },
};

export default function () {
  const headers = API_KEY ? { Authorization: `Bearer ${API_KEY}` } : {};
  const res = http.get(`${BASE_URL}${TARGET_PATH}`, { headers });
  if (exec.scenario.name === "measure") {
    if (res.status === 200) {
      status200.add(1);
    } else if (res.status === 429) {
      status429.add(1);
    } else if (res.status === 503) {
      status503.add(1);
    } else {
      statusOther.add(1);
    }
  }
  check(res, { "status is 200": (r) => r.status === 200 });
}