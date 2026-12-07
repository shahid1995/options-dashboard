"use client";
import { useEffect, useState, useMemo, useCallback, useRef } from "react";
import {
  getStatus,
  getExpiries,
  getChain,
  isAuthError,
  getPaperJournal,
  getMarketStatus,
  getPaperPositions,
  getPaperPortfolio,
  getPaperAnalytics,
  getPaperCapital,
  getBrokerProfile,
  submitPaperExecution,
  getAmoNextSession,
  queueAmoOrder,
  getAmoOrders,
  cancelAmoOrder,
  exitPaperPosition,
  exitPaperStrategy,
  exitAllPaperPositions,
  resetPaperPortfolio as apiResetPaperPortfolio,
} from "@/lib/api";
import { STRATEGIES, STRATEGY_CATEGORIES, strategiesFor } from "@/lib/strategies";
import { pnlAt, payoffGrid } from "@/lib/calculations/payoff";
import { calculateStrategy } from "@/lib/calculations/strategyCalculator";
import { analyzeCapital } from "@/lib/calculations/analyticalCapital";
import { calculateReturnOnCapital, calculateReturnOnRiskCapital } from "@/lib/calculations/capitalEfficiency";
import { calculateScenario, calculateScenarioMatrix } from "@/lib/calculations/scenario";
import { estimatedBasisLabel } from "@/lib/capital";
import { calculateStrategyGreeks } from "@/lib/calculations/greekAnalytics";
import ScenarioPanel from "./ScenarioPanel";
import GreekAnalyticsPanel from "./GreekAnalyticsPanel";
import IVAnalyticsPanel from "./IVAnalyticsPanel";
import AnalyticsPanel from "./AnalyticsPanel";
import PortfolioAnalyticsPanel from "./PortfolioAnalyticsPanel";
import CapitalPanel from "./CapitalPanel";
import BrokerConnectionPanel from "./BrokerConnectionPanel";
import JournalPanel from "./JournalPanel";
import { BulkExitModal, BulkExitResultBanner } from "./BulkExit";
import {
  makeLeg,
  addLeg,
  updateLeg as updateLegIn,
  removeLeg as removeLegFrom,
  changeLegStrike as changeLegStrikeIn,
  changeLegExpiry as changeLegExpiryIn,
  duplicateLegIn,
  reverseLegIn,
  resetLegPrices as refreshLegPrices,
  applyShift as shiftLegs,
  applyWidth as widenLegs,
  buildHedgeLeg,
  addHedgeLeg,
  removeLastHedgeLeg,
  priceForLeg,
} from "@/lib/strategy/strategy";
import { buildStrategyContext, buildChainContext, requiredExpiries, missingChainExpiries } from "@/lib/strategy/strategyUtils";
import { validateLeg, validateStrategy, validateExecution } from "@/lib/strategy/strategyValidation";
import { newStrategyId, deriveStrategy, strategySourceLabel } from "@/lib/strategy/strategyIdentity";
import { historyToCsv, strategyStats, recordEquityPoint, isWithinMarketHours, sanitizeEquityHistory } from "@/lib/paperUtils";
import {
  AMO_REVIEW_INVALIDATED_MSG,
  AMO_STATUS_LABELS,
  amoCardTiming,
  amoIdempotencyKey,
  amoLegIdentity,
  amoLimitsPresent,
  amoMarketVerifiedClosed,
  amoQueueErrorMessage,
  amoQueueOutcome,
  amoStatusMessage,
  buildAmoRequest,
  buildBulkExitRequest,
  buildExecutionRequest,
  buildExitRequest,
  bulkExitDisplay,
  dispatchReviewedConfirm,
  filterPositionsByStrategy,
  openStrategyGroups,
  paperErrorMessage,
  portfolioDisplay,
  reconcileAmoLimits,
  resolveReviewedExecution,
  reviewPanelTiming,
  sameAmoLimitPrices,
  strategyFilterOptions,
  toFrontendPosition,
  unrealizedPnl as markUnrealizedPnl,
  validateExitQuantity,
} from "@/lib/portfolio";
import { nseCalendarStatus, priceModeLabel, sessionStateLabel, MARKET_STATUS_LABELS, MARKET_CLOSED_MSG, MARKET_UNKNOWN_MSG } from "@/lib/marketStatus";
import { formatOptionPrice, NIFTY_OPTION_TICK_SIZE, roundOptionPrice } from "@/lib/pricing";
import { loadJSON, saveJSON } from "@/lib/storage";
import {
  getStrategyTemplates,
  createStrategyTemplate,
  updateStrategyTemplate,
  duplicateStrategyTemplate,
  deleteStrategyTemplate,
  resolveTemplateLegs,
  executeTemplatePreview,
  executeTemplate,
} from "@/lib/api";
import {
  templateToFrontendLegs,
  frontendLegsToTemplatePayload,
  legSummary,
  legCountLabel,
  detectResolutionChanges,
} from "@/lib/templates";
import { C, TopNav, SymbolTabs, Centered, SessionExpired, Stat, StepButton, ShapeIcon, fmtIN, LOT_SIZES, useIsMobile } from "@/lib/ui";
import { Metric, Badge, Table, ActionButton, EmptyState, LoadingState, ErrorState } from "@/components/app/core";
import {
  ComposedChart, Bar, Line, Area, LineChart, XAxis, YAxis, CartesianGrid, Tooltip, ReferenceLine, ResponsiveContainer,
} from "recharts";

const PAPER_KEY = "options_dashboard_paper_v1";
const DEFAULT_STARTING_CAPITAL = 500000;
const DRAFTS_KEY = "options_dashboard_drafts_v1";
// SAVED_KEY removed in Phase 6.7 — replaced by backend-backed My Strategies

const LEG_COLORS = [C.green, C.red, "#5B9BD5", "#B48AD9", "#E0A33A", "#5AC8C8", "#F283B4", "#7FBF7F"];

const fmtExpiry = (iso) => {
  if (!iso) return "—";
  const d = new Date(`${iso}T00:00:00`);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleDateString("en-IN", { day: "2-digit", month: "short" });
};

// Fluid type scale: interpolates px font-size from `min` (narrow screens) up to
// `max` (≥1920px viewports) so headings stay crisp on high-res displays.
const fluid = (min, max) => `clamp(${min}px, ${min}px + ${((max - min) * 100) / 1920}vw, ${max}px)`;

export default function PaperTradingPage() {
  // ---- All hooks declared up top, unconditionally ----
  const [loggedIn, setLoggedIn] = useState(null);
  const [sessionExpired, setSessionExpired] = useState(false);
  const [error, setError] = useState(null);
  const [symbol, setSymbol] = useState("NIFTY");
  const [expiries, setExpiries] = useState([]);
  const [expiry, setExpiry] = useState(null);
  const [chainCache, setChainCache] = useState({}); // { [expiryDate]: chainResponse }
  const isMobile = useIsMobile();

  const [legs, setLegs] = useState([]);
  const [strategyName, setStrategyName] = useState(null);
  // ---- Strategy identity (Phase 1): stable id/source/createdAt alongside the
  // name, so templates, custom builds, drafts and saved strategies stay
  // distinguishable and edits never silently rename a strategy. ----
  const [strategyId, setStrategyId] = useState(() => newStrategyId());
  const [strategyCreatedAt, setStrategyCreatedAt] = useState(() => new Date().toISOString());
  const [strategySource, setStrategySource] = useState("custom");
  const [reviewOpen, setReviewOpen] = useState(false);
  // Issue #160 (review intent): the execution timing the OPEN review was
  // opened for ("regular" | "amo" | null). Confirmation is dispatched from
  // this frozen value, never from the mutable `orderTiming` selection, so a
  // timing change or market reopen while the panel is open can never turn a
  // reviewed AMO into an immediate execution or a regular order into an AMO.
  const [reviewTiming, setReviewTiming] = useState(null);
  const [multiplier, setMultiplier] = useState(1);
  const [lotSize, setLotSize] = useState(LOT_SIZES.NIFTY);
  const [category, setCategory] = useState("Bullish");
  const [payoffTab, setPayoffTab] = useState("graph");
  const [targetPct, setTargetPct] = useState(0);

  // ---- New UI state for the 40/60 strategy-lab layout ----
  const [shift, setShift] = useState(0);
  const [width, setWidth] = useState(0);
  const [hedge, setHedge] = useState(0);
  const [builderTab, setBuilderTab] = useState("ready");
  const [showAddLeg, setShowAddLeg] = useState(false);
  const [drafts, setDrafts] = useState([]);
  const [myTemplates, setMyTemplates] = useState([]);
  const [myTemplatesLoading, setMyTemplatesLoading] = useState(false);
  const [myTemplatesError, setMyTemplatesError] = useState(null);
  const [saveDialogOpen, setSaveDialogOpen] = useState(false);
  const [editingTemplateId, setEditingTemplateId] = useState(null);
  const [renameDialogTemplateId, setRenameDialogTemplateId] = useState(null);
  const [renameValue, setRenameValue] = useState("");
  const [deleteConfirmId, setDeleteConfirmId] = useState(null);
  // Phase 6.8E: dynamic template re-evaluation state
  const [dynamicResolution, setDynamicResolution] = useState(null); // last resolution result
  const [dynamicResolutionLoading, setDynamicResolutionLoading] = useState(false);
  const [dynamicResolutionError, setDynamicResolutionError] = useState(null);
  const [dynamicTemplateId, setDynamicTemplateId] = useState(null); // currently loaded dynamic template ID  const [dynamicResolutionSnapshot, setDynamicResolutionSnapshot] = useState(null); // snapshot for change detection
  // Phase 6.9: execution-time change confirmation state
  const [executePreviewResult, setExecutePreviewResult] = useState(null);
  const [executeConfirmOpen, setExecuteConfirmOpen] = useState(false);
  const [executeConfirmLoading, setExecuteConfirmLoading] = useState(false);
  // Phase 6.10: retry-safe execution identity
  const currentClientOrderIdRef = useRef(null);
  const [lastFailedExecution, setLastFailedExecution] = useState(null);


  const [fundsOpen, setFundsOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [spotChg, setSpotChg] = useState(null);
  const firstSpotRef = useRef(null);

  // Phase 5.0: paper portfolio state mirrors the SERVER (the backend decides
  // fills, positions, cash and realized P&L). These are display mirrors only.
  const [portfolio, setPortfolio] = useState(null);
  const [portfolioError, setPortfolioError] = useState(null);
  // Phase 5.1: ONE authoritative analytics payload (summary + performance +
  // equity curve + drawdown + strategy groups + journal). Display mirror only.
  const [analytics, setAnalytics] = useState(null);
  const [analyticsError, setAnalyticsError] = useState(null);
  // Phase 6.0: server-authoritative capital summary (premium outlay, broker
  // margin, estimated capital, paper capital — source/status classified).
  const [capital, setCapital] = useState(null);
  const [capitalError, setCapitalError] = useState(null);
  // Phase 6.4.1: broker connection diagnostics — read-only profile card. The
  // backend owns the broker call (user-scoped, short TTL cache); the page
  // only mirrors the result and re-fetches on manual refresh. Never polled.
  const [brokerProfile, setBrokerProfile] = useState(null);
  const [brokerProfileError, setBrokerProfileError] = useState(null);
  const [brokerProfileLoading, setBrokerProfileLoading] = useState(false);
  const [paperCash, setPaperCash] = useState(DEFAULT_STARTING_CAPITAL);
  const [paperStartingCapital, setPaperStartingCapital] = useState(DEFAULT_STARTING_CAPITAL);
  const [paperPositions, setPaperPositions] = useState([]);
  const [paperHistory, setPaperHistory] = useState([]);
  const [equityHistory, setEquityHistory] = useState([]);
  const [journal, setJournal] = useState(null);
  const [journalError, setJournalError] = useState(null);
  const [journalPage, setJournalPage] = useState(0);
  // Per-position exit quantity (lots) for partial exits; defaults to full.
  const [exitQtyMap, setExitQtyMap] = useState({});
  // Phase 5.2: bulk exit (EXIT STRATEGY / EXIT ALL) — modal + result mirror.
  // The backend owns the operation; these are display state only.
  const [bulkExitModal, setBulkExitModal] = useState(null); // { kind: "STRATEGY" | "ACCOUNT", target }
  const [bulkBusy, setBulkBusy] = useState(false);
  const [bulkError, setBulkError] = useState(null);
  const [bulkResult, setBulkResult] = useState(null);
  const bulkInFlightRef = useRef(false);

  // ---- Market-hours execution gate ----
  const [marketStatus, setMarketStatus] = useState(null); // { status, source, message, checkedAt, tradeDate }
  const [marketStatusError, setMarketStatusError] = useState(false);
  const [orderInFlight, setOrderInFlight] = useState(false);
  const orderInFlightRef = useRef(false);

  // ---- Issue #160: paper After Market Orders (AMO) ----
  // Order TIMING ("regular" | "amo") is a separate axis from order TYPE: Stage 1
  // AMO is LIMIT-only. A queued AMO is a record in StrikeNova's own durable
  // queue — never an exchange order and never sent to Upstox. No position,
  // cash, journal or P&L row exists until the backend simulates a fill.
  const [orderTiming, setOrderTiming] = useState("regular");
  const [amoSession, setAmoSession] = useState(null); // next verified session
  const [amoSessionError, setAmoSessionError] = useState(null);
  const [amoLimitPrices, setAmoLimitPrices] = useState({}); // leg id -> LIMIT
  const [amoOrders, setAmoOrders] = useState([]);
  const [amoError, setAmoError] = useState(null);
  const [amoQueueError, setAmoQueueError] = useState(null);
  const [amoNotice, setAmoNotice] = useState(null);
  const [amoCancelInFlight, setAmoCancelInFlight] = useState(null);
  // The cancel mutex. The state above is only the render indicator; two clicks
  // before a re-render read the same rendered value, so a state check cannot
  // make the guard atomic. This ref is checked and set synchronously, so only
  // the first confirmed cancellation runs — whichever card it targets; the
  // backend CAS still protects the order itself.
  const amoCancelInFlightRef = useRef(null);
  // A failed cancel is reported here rather than through `amoError`: the
  // cancel path reloads the list, and a successful reload clears `amoError`,
  // which would silently discard the error the user needs to see.
  const [amoCancelError, setAmoCancelError] = useState(null);
  // Issue #160: the idempotency key for the ticket currently in review, stored
  // with the material-contents signature it was issued for. A retry of the
  // UNCHANGED request reuses the same key (so the backend replays the AMO
  // instead of queueing a second one), while any material edit — underlying,
  // leg, strike, expiry, side, quantity or limit — changes the signature and
  // therefore mints a fresh key: an edited ticket can never replay the
  // original AMO. Cleared once the queue succeeds.
  const amoClientOrderIdRef = useRef(null);
  // The leg id -> identity map each frozen LIMIT price belongs to (see the
  // reconciliation effect below).
  const amoLimitIdentitiesRef = useRef({});
  // The frozen leg id -> LIMIT price map is held in a ref as its single source
  // of truth: the request builder and reconciliation read it synchronously,
  // while the state below is only the render mirror. Every write goes through
  // `commitAmoLimitPrices`, so no ref is ever mutated from inside a React state
  // updater (which StrictMode may replay) and an identical write is a no-op.
  const amoLimitPricesRef = useRef({});
  const commitAmoLimitPrices = useCallback((next) => {
    const value = next ?? {};
    if (sameAmoLimitPrices(amoLimitPricesRef.current, value)) return;
    amoLimitPricesRef.current = value;
    setAmoLimitPrices(value);
  }, []);

  const refreshMarketStatus = useCallback(async () => {
    try {
      const st = await getMarketStatus();
      setMarketStatus(st);
      setMarketStatusError(false);
    } catch (e) {
      // Backend unreachable: keep the badge in a blocked "unable to verify"
      // state and only attach the local calendar's expectation as context.
      // The execution gate never trusts a stale badge — it re-validates live.
      const cal = nseCalendarStatus(new Date());
      setMarketStatusError(true);
      setMarketStatus({
        status: "unknown",
        source: "calendar-local",
        expected: cal.status,
        tradeDate: cal.tradeDate,
        checkedAt: new Date().toISOString(),
        message: `Could not verify market status with the server. Local calendar expects: ${cal.reason}`,
      });
    }
  }, []);

  useEffect(() => {
    if (loggedIn !== true) return;
    refreshMarketStatus();
    const t = setInterval(refreshMarketStatus, 60_000);
    return () => clearInterval(t);
  }, [loggedIn, refreshMarketStatus]);

  // Exact execution-time check. Never trusts the badge: re-queries the server
  // gate at the moment an order is submitted. Closed or unknown → rejected;
  // a failed check is treated as "unable to verify" (never as open).
  const assertMarketOpen = useCallback(async () => {
    try {
      const st = await getMarketStatus();
      setMarketStatus(st);
      setMarketStatusError(false);
      if (st.status === "open") return null;
      return st.status === "unknown" ? MARKET_UNKNOWN_MSG : MARKET_CLOSED_MSG;
    } catch (e) {
      setMarketStatusError(true);
      return MARKET_UNKNOWN_MSG;
    }
  }, []);

  const loadChain = useCallback(async (expiryDate) => {
    if (!expiryDate) return;
    try {
      const data = await getChain(symbol, expiryDate);
      setChainCache((prev) => ({ ...prev, [expiryDate]: data }));
      setError(null);
    } catch (e) {
      if (isAuthError(e)) setSessionExpired(true);
      else setError(e.message);
    }
  }, [symbol]);

  useEffect(() => {
    getStatus()
      .then((s) => setLoggedIn(s.logged_in))
      .catch((e) => {
        setError(e.message);
        setLoggedIn(false);
      });
  }, []);

  useEffect(() => {
    if (!loggedIn) return;
    setExpiry(null);
    setExpiries([]);
    setChainCache({});
    setLegs([]);
    setStrategyName(null);
    setLotSize(LOT_SIZES[symbol] ?? LOT_SIZES.NIFTY);
    firstSpotRef.current = null;
    setSpotChg(null);
    getExpiries(symbol)
      .then((d) => {
        setExpiries(d.expiries);
        if (d.expiries.length) setExpiry(d.expiries[0]);
      })
      .catch((e) => {
        if (isAuthError(e)) setSessionExpired(true);
        else setError(e.message);
      });
  }, [loggedIn, symbol]);

  // Multi-expiry chain requirements (Phase 2.1): every expiry referenced by
  // the legs must have its chain loaded before the strategy can be priced or
  // validated for execution. Calendar/diagonal templates add a second expiry
  // the moment they are applied — the auto-load effect below fetches any
  // missing chain, and the poll loop keeps it fresh.
  const requiredExps = useMemo(() => requiredExpiries(legs), [legs]);

  // Poll every chain the strategy needs every 5s: the selected expiry plus any
  // expiry referenced by legs (multi-expiry strategies). Keeping every required
  // chain fresh means leg premiums and position LTPs come from the right
  // expiry even when the strategy spans two expiries. The key is stringified so
  // a re-priced legs array (same expiries) never restarts the interval.
  const pollKey = [expiry, ...requiredExps].filter(Boolean).join(",");
  const pollTargets = useMemo(() => (pollKey ? pollKey.split(",") : []), [pollKey]);

  // Phase 6.4.1: option-chain diagnostic input — how many of the currently
  // required chains are loaded (derived from the EXISTING chain cache; the
  // diagnostics layer never fetches).
  const optionChainDiagnosticInput = useMemo(() => {
    const required = pollTargets.filter(Boolean);
    const loaded = required.filter((exp) => chainCache[exp]?.chain?.length > 0).length;
    return { required: required.length, loaded };
  }, [pollTargets, chainCache]);

  useEffect(() => {
    if (!loggedIn || pollTargets.length === 0) return;
    let cancelled = false;
    const tick = () => {
      if (!cancelled) pollTargets.forEach((exp) => loadChain(exp));
    };
    tick();
    const interval = setInterval(tick, 5000);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, [loggedIn, pollTargets, loadChain]);

  // Phase 5.0: positions / cash / history are SERVER-AUTHORITATIVE (persisted
  // in the backend database, never decided client-side). Only the session's
  // equity chart is kept locally, as a pure visualization of fetched state.
  useEffect(() => {
    try {
      const saved = window.localStorage.getItem(PAPER_KEY);
      if (saved) {
        const parsed = JSON.parse(saved);
        setEquityHistory(sanitizeEquityHistory(parsed.equityHistory ?? []));
      }
    } catch (e) {
      console.warn("Could not load equity history from localStorage:", e);
    }
  }, []);

  useEffect(() => {
    try {
      window.localStorage.setItem(PAPER_KEY, JSON.stringify({ equityHistory }));
    } catch (e) {
      console.warn("Could not save equity history to localStorage:", e);
    }
  }, [equityHistory]);

  // Draft portfolios + saved strategies (localStorage)
  useEffect(() => {
    setDrafts(loadJSON(DRAFTS_KEY, []));
  }, []);

  useEffect(() => {
    saveJSON(DRAFTS_KEY, drafts);
  }, [drafts]);

  // Phase 6.7: load user's saved strategy templates from backend
  const loadMyTemplates = useCallback(async () => {
    setMyTemplatesLoading(true);
    setMyTemplatesError(null);
    try {
      const data = await getStrategyTemplates();
      setMyTemplates(data);
    } catch (e) {
      setMyTemplatesError(e.response?.data?.detail || e.message || "Failed to load templates");
    } finally {
      setMyTemplatesLoading(false);
    }
  }, []);

  useEffect(() => {
    if (loggedIn) loadMyTemplates();
  }, [loggedIn, loadMyTemplates]);

  // Load the DB-backed paper journal (account, stats, trade log).
  const loadJournal = useCallback(() => {
    getPaperJournal()
      .then(setJournal)
      .catch((e) => setJournalError(e.message));
  }, []);

  // Phase 6.4.1: load the broker profile + connection diagnostics (read-only).
  // The backend verifies the Upstox connection server-side and returns the
  // normalized safe profile. ``refresh`` bypasses the backend's short
  // user-scoped TTL cache (manual Refresh Connection). Never polled.
  const loadBrokerProfile = useCallback(async (refresh = false) => {
    setBrokerProfileLoading(true);
    try {
      const result = await getBrokerProfile(refresh);
      setBrokerProfile(result);
      setBrokerProfileError(null);
    } catch (e) {
      if (isAuthError(e)) {
        setSessionExpired(true);
        return;
      }
      setBrokerProfileError(paperErrorMessage(e));
    } finally {
      setBrokerProfileLoading(false);
    }
  }, []);

  // Phase 5.0: load the SERVER-AUTHORITATIVE portfolio (summary + positions).
  // The backend decides positions, cash, realized P&L and order status; the
  // frontend only mirrors what it returns.
  const loadPortfolio = useCallback(async () => {
    try {
      const [port, positions, analytics, capital] = await Promise.all([
        getPaperPortfolio(),
        getPaperPositions(),
        getPaperAnalytics(),
        getPaperCapital(),
      ]);
      setPortfolio(port);
      setAnalytics(analytics);
      setCapital(capital);
      setCapitalError(null);
      setAnalyticsError(null);
      setPortfolioError(null);
      const summary = portfolioDisplay(port);
      setPaperStartingCapital(summary.startingCash);
      setPaperCash(summary.availableCash ?? summary.startingCash);
      const shaped = positions.map(toFrontendPosition);
      setPaperPositions(shaped);
      setExitQtyMap((prev) => {
        const next = {};
        shaped.forEach((p) => { next[p.positionId] = prev[p.positionId] ?? p.qty; });
        return next;
      });
    } catch (e) {
      setPortfolioError(paperErrorMessage(e));
      setAnalyticsError(paperErrorMessage(e));
      setCapitalError(paperErrorMessage(e));
    }
  }, []);

  // Issue #160: the caller's own queued/scheduled AMO records (ownership is
  // enforced server-side). Display mirror only — the backend owns the state.
  const loadAmoOrders = useCallback(async () => {
    try {
      const data = await getAmoOrders();
      setAmoOrders(data.orders ?? []);
      setAmoError(null);
    } catch (e) {
      if (isAuthError(e)) {
        setSessionExpired(true);
        return;
      }
      setAmoError(paperErrorMessage(e));
    }
  }, []);

  // The session an AMO placed now would be scheduled into. Fails closed when
  // the target date is outside the verified NSE calendar coverage.
  const loadAmoNextSession = useCallback(async () => {
    try {
      const info = await getAmoNextSession();
      setAmoSession(info);
      setAmoSessionError(null);
    } catch (e) {
      if (isAuthError(e)) {
        setSessionExpired(true);
        return;
      }
      setAmoSession(null);
      setAmoSessionError(paperErrorMessage(e));
    }
  }, []);

  // The queue is NOT fetched here: it is only rendered on the Scheduled AMO
  // tab, so the fetch below (and every explicit refresh after a queue, cancel
  // or replay) owns it. A user who never opens that tab sends no request.
  useEffect(() => {
    if (!loggedIn) return;
    loadPortfolio();
    loadJournal();
    loadBrokerProfile();
  }, [loggedIn, loadPortfolio, loadJournal, loadBrokerProfile]);

  // Opening the Scheduled AMO tab re-reads the queue: a queued AMO can settle
  // (fill/reject/expire) on the backend while the user is on another tab, so
  // the list must not be whatever was last loaded.
  useEffect(() => {
    if (loggedIn && builderTab === "amo") loadAmoOrders();
  }, [loggedIn, builderTab, loadAmoOrders]);

  useEffect(() => {
    if (!loggedIn || orderTiming !== "amo") return;
    loadAmoNextSession();
  }, [loggedIn, orderTiming, loadAmoNextSession]);

  // AMO timing is only offered while the SERVER-resolved session says regular
  // execution is unavailable. If the session is (re)verified as open, return
  // to regular timing instead of keeping an AMO selection hidden from the UI.
  useEffect(() => {
    if (orderTiming === "amo" && marketStatus?.status === "open") {
      setOrderTiming("regular");
      setAmoQueueError(null);
      amoLimitIdentitiesRef.current = {};
      commitAmoLimitPrices({});
    }
  }, [orderTiming, marketStatus, commitAmoLimitPrices]);

  // The ONE cleanup for every way an open AMO review is invalidated: the effect
  // below (the server status changed under the review) and the confirm-time
  // guard in `executeReviewed` (the review was already stale when confirmed).
  // Two copies used to drift — the confirm path left the timing selector on
  // "AMO" and the reviewed limit prices frozen. Both paths call THIS, so an
  // invalidated review always closes completely and never becomes a regular
  // order. `commitAmoLimitPrices` is stable, so the helper identity is stable
  // and the effect cannot re-run for a new one.
  const invalidateAmoReview = useCallback(() => {
    setReviewOpen(false);
    setReviewTiming(null);
    setOrderTiming("regular");
    setAmoQueueError(null);
    amoLimitIdentitiesRef.current = {};
    commitAmoLimitPrices({});
    setAmoNotice(AMO_REVIEW_INVALIDATED_MSG);
  }, [commitAmoLimitPrices]);

  // Issue #160 (review intent): an open AMO review stays valid only while the
  // SERVER still verifies the market as closed. The frozen reviewed intent is
  // re-resolved whenever the status changes; a reopen (or a status that can no
  // longer be verified) CLOSES the review, so the ticket the user reviewed as
  // an AMO can never be confirmed as an immediate execution and is never
  // silently converted into a regular order. Only a new review can proceed.
  useEffect(() => {
    if (!reviewOpen || reviewTiming !== "amo") return;
    const { action } = resolveReviewedExecution({ reviewTiming, marketStatus, marketStatusError });
    if (action === "amo") return;
    invalidateAmoReview();
  }, [reviewOpen, reviewTiming, marketStatus, marketStatusError, invalidateAmoReview]);

  // Issue #160: keep the frozen LIMIT prices tied to the instrument they were
  // entered for. A leg keeps its typed price only while its material identity
  // (underlying, expiry, strike, side, quantity) is unchanged; a new or changed
  // leg is re-seeded from that leg's OWN current chain price, and removed legs
  // are dropped — a price is never carried across instruments or leg edits.
  // The reconciliation is computed OUTSIDE any state updater and the result is
  // committed through one writer: no ref is mutated while React is replaying
  // an updater (StrictMode double-invokes them), and an unchanged result never
  // re-renders. This effect is also the only seeding path — entering AMO timing
  // runs it — so there is no second, differently-identity-checked seed.
  useEffect(() => {
    if (orderTiming !== "amo") {
      amoLimitIdentitiesRef.current = {};
      return;
    }
    const next = reconcileAmoLimits({
      prices: amoLimitPricesRef.current,
      identities: amoLimitIdentitiesRef.current,
      legs,
      legIdentity: (l) => amoLegIdentity(l, { symbol, lotSize, multiplier }),
      legPrice: (l) => l.price,
    });
    amoLimitIdentitiesRef.current = next.identities;
    commitAmoLimitPrices(next.prices);
  }, [legs, orderTiming, symbol, lotSize, multiplier, commitAmoLimitPrices]);

  // Closed-trade history for the CSV export + per-strategy stats is derived
  // from the backend journal (trades the server actually closed).
  useEffect(() => {
    if (!journal) return;
    const closed = (journal.trades ?? [])
      .filter((t) => t.status === "closed")
      .flatMap((t) =>
        t.legs.map((l) => ({
          symbol: l.symbol,
          type: l.option_type,
          strike: l.strike_price,
          expiry: l.expiration_date,
          action: l.action,
          qty: l.quantity,
          lotSize: l.lot_size,
          strategyName: t.strategy_tag ?? "Custom",
          entryPremium: l.premium,
          exitPrice: l.exit_price,
          realizedPnl: l.realized_pnl,
          entryTime: l.entry_at,
          exitTime: l.exit_at,
          tradeId: t.id,
        }))
      );
    setPaperHistory(closed);
  }, [journal]);

  const primaryChain = chainCache[expiry];
  const spot = primaryChain?.underlying_spot_price ?? null;

  const strikesSorted = useMemo(
    () => (primaryChain ? primaryChain.chain.map((r) => r.strike).sort((a, b) => a - b) : []),
    [primaryChain]
  );

  const chainByStrike = useMemo(() => {
    const map = new Map();
    if (primaryChain) primaryChain.chain.forEach((r) => map.set(r.strike, r));
    return map;
  }, [primaryChain]);

  const atmIndex = useMemo(() => {
    if (!spot || strikesSorted.length === 0) return 0;
    let best = 0;
    let bestDiff = Infinity;
    strikesSorted.forEach((s, i) => {
      const diff = Math.abs(s - spot);
      if (diff < bestDiff) {
        bestDiff = diff;
        best = i;
      }
    });
    return best;
  }, [spot, strikesSorted]);

  // Chain context for the pure strategy-domain helpers (leg mutations and
  // the Shift / Width / Hedge transformations).
  const chainCtx = useMemo(
    () => buildChainContext({ chainCache, strikes: strikesSorted, chainByStrike, spot, atmIndex, expiry }),
    [chainCache, strikesSorted, chainByStrike, spot, atmIndex, expiry]
  );

  // Any structural edit to a loaded template / saved strategy converts it to a
  // modified strategy — the name is kept, only the source changes, so the user
  // is never surprised by a renamed strategy after a small tweak.
  const markStrategyEdited = useCallback(() => {
    setStrategySource((s) => (s === "template" || s === "saved" ? "modified" : s));
  }, []);

  // When a chain for an expiry that legs reference first loads (expiry change,
  // calendar/diagonal template), refresh those legs' premiums only — never
  // reprice legs against the wrong expiry via the primary-chain fallback.
  const loadedChainKeysRef = useRef(null);
  useEffect(() => {
    const keys = Object.keys(chainCache);
    const fresh = loadedChainKeysRef.current == null ? [] : keys.filter((k) => !loadedChainKeysRef.current.has(k));
    loadedChainKeysRef.current = new Set(keys);
    if (fresh.length === 0 || legs.length === 0) return;
    if (!legs.some((l) => l.expiry && fresh.includes(l.expiry))) return;
    setLegs((prev) =>
      prev.map((l) => {
        if (!l.expiry || !fresh.includes(l.expiry)) return l;
        const price = priceForLeg(chainCtx, l.type, l.strike, l.expiry);
        return price == null ? l : { ...l, price };
      })
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chainCache, chainCtx, legs.length]);

  // Request any chain the strategy references that is not loaded yet. This is
  // what makes calendar/diagonal templates work end-to-end: the moment a
  // second expiry enters the legs, its chain is fetched automatically (the
  // fresh-chain effect above then re-prices those legs from the correct
  // expiry's data). In-flight requests are tracked so a re-render never fires
  // a duplicate fetch; a failed load is retried by the poll loop above.
  const requestedChainsRef = useRef(new Set());
  useEffect(() => {
    const missing = missingChainExpiries(legs, chainCache);
    if (missing.length === 0) return;
    missing.forEach((exp) => {
      if (requestedChainsRef.current.has(exp)) return;
      requestedChainsRef.current.add(exp);
      loadChain(exp).finally(() => requestedChainsRef.current.delete(exp));
    });
  }, [legs, chainCache, loadChain]);

  // Session change % for the header (vs the first spot seen for this symbol).
  useEffect(() => {
    if (spot == null) return;
    if (firstSpotRef.current == null) firstSpotRef.current = spot;
    else setSpotChg(((spot - firstSpotRef.current) / firstSpotRef.current) * 100);
  }, [spot]);

  // P&L at a given underlying price, for the current legs
  const pnlAtPrice = useCallback((price) => pnlAt(legs, price, { lotSize, multiplier }), [legs, lotSize, multiplier]);

  // Single authoritative calculation entry point: payoff curve, risk profile,
  // breakevens and return metrics all flow from `calculateStrategy` (see
  // lib/calculations/strategyCalculator.js).
  const calc = useMemo(
    () => calculateStrategy(legs, { strikes: strikesSorted, lotSize, multiplier }),
    [legs, strikesSorted, lotSize, multiplier]
  );
  const { maxProfit, maxLoss, maxProfitUnlimited, maxLossUnlimited, netPerLot, netTotal, roi, roiUnlimited, rewardRisk, rewardRiskUnlimited, breakevens } = calc;

  // Live strategy identity: the pure domain model derived from builder state.
  const strategy = useMemo(
    () =>
      deriveStrategy({
        id: strategyId,
        name: strategyName,
        underlying: symbol,
        primaryExpiry: expiry,
        legs,
        source: strategySource,
        createdAt: strategyCreatedAt,
      }),
    [strategyId, strategyName, symbol, expiry, legs, strategySource, strategyCreatedAt]
  );

  // Expiries still missing from the cache while the strategy references them
  // (drives the inline loading hint under the legs table).
  const missingRequiredExpiries = useMemo(() => missingChainExpiries(legs, chainCache), [legs, chainCache]);

  // Structural validation, shown inline under the legs table; and the
  // pre-execution validation (structure + market status + chain availability)
  // that drives the review panel.
  const validation = useMemo(() => validateStrategy(legs), [legs]);
  const chainStrikesByExpiry = useMemo(() => {
    const out = {};
    Object.entries(chainCache).forEach(([exp, ch]) => {
      if (ch?.chain) out[exp] = ch.chain.map((r) => r.strike).sort((a, b) => a - b);
    });
    return out;
  }, [chainCache]);
  const executionValidation = useMemo(
    () => validateExecution(legs, { marketStatus, chains: chainStrikesByExpiry, expiries }),
    [legs, marketStatus, chainStrikesByExpiry, expiries]
  );

  // The review flow never survives an emptied builder.
  useEffect(() => {
    if (legs.length === 0) setReviewOpen(false);
  }, [legs]);

  // Display price grid for the payoff chart: strategy strikes + visible
  // chain + spot + padded tails (never below 0). Visualization only — the
  // theoretical risk numbers come from the calc engine, not from this grid.
  const displayStrikes = useMemo(
    () => payoffGrid({ strikes: strikesSorted, breakpoints: calc.theoreticalBreakpoints, spot }),
    [strikesSorted, calc, spot]
  );

  // Payoff chart data: one point per display-grid price (OI bars only appear
  // at real chain strikes). The P&L is exact at any price via the shared
  // payoff math; rounding here is display-only.
  const payoffData = useMemo(() => {
    if (displayStrikes.length === 0) return [];
    return displayStrikes.map((strike) => {
      const row = chainByStrike.get(strike);
      return {
        strike,
        pnl: legs.length ? Math.round(pnlAt(legs, strike, { lotSize, multiplier })) : 0,
        callOI: row?.call.oi ?? 0,
        putOI: row?.put.oi ?? 0,
      };
    });
  }, [displayStrikes, chainByStrike, legs, lotSize, multiplier]);

  // Strategy Chart data: one line per leg plus the combined position.
  const legPayoffData = useMemo(() => {
    if (strikesSorted.length === 0 || legs.length === 0) return [];
    return calc.perLegCurve.map((p) => {
      const point = { strike: p.strike };
      p.legPnl.forEach((pnl, i) => {
        point[`leg${i}`] = Math.round(pnl);
      });
      point.combined = Math.round(p.combined);
      return point;
    });
  }, [strikesSorted, legs, calc]);

  const targetPrice = spot ? spot * (1 + targetPct / 100) : null;
  const targetPnl = targetPrice != null ? pnlAtPrice(targetPrice) : null;

  const daysToExpiry = expiry
    ? Math.max(0, Math.ceil((new Date(`${expiry}T00:00:00`) - new Date()) / 86400000))
    : null;
  const expiryFillPct = daysToExpiry != null ? Math.min(100, Math.max(0, ((30 - daysToExpiry) / 30) * 100)) : 0;

  // ---- Scenario Analysis (Phase 3) ----
  // Analytical only: prices the strategy under hypothetical spot / IV / time /
  // rate / dividend inputs with the Black-Scholes model. It never touches
  // paper execution, positions, cash or the journal (Phase 3).
  const [scenSpotPct, setScenSpotPct] = useState(0); // decimal: +0.01 = +1%
  const [scenIvShift, setScenIvShift] = useState(0); // volatility points: 0.02 = +2 vol
  const [scenTimeDays, setScenTimeDays] = useState(0); // whole days forward
  const [scenRate, setScenRate] = useState(0); // percent, configurable (default 0)
  const [scenDiv, setScenDiv] = useState(0); // percent, configurable (default 0)
  const [scenGridAxis, setScenGridAxis] = useState("spotIv"); // spotIv | spotTime | ivTime

  const scenarioContext = useMemo(
    () => ({
      spot,
      valuationDate: new Date().toISOString().slice(0, 10),
      interestRate: (scenRate || 0) / 100,
      dividendYield: (scenDiv || 0) / 100,
      chainCache,
      lotSize,
      multiplier,
    }),
    [spot, scenRate, scenDiv, chainCache, lotSize, multiplier]
  );
  const scenarioState = useMemo(
    () => ({ spotPct: scenSpotPct, ivShift: scenIvShift, timeShiftDays: scenTimeDays }),
    [scenSpotPct, scenIvShift, scenTimeDays]
  );
  const scenarioResult = useMemo(
    () => (legs.length ? calculateScenario(legs, scenarioContext, scenarioState) : null),
    [legs, scenarioContext, scenarioState]
  );
  const scenarioMatrix = useMemo(
    () => (legs.length ? calculateScenarioMatrix(legs, scenarioContext, { axis: scenGridAxis }) : null),
    [legs, scenarioContext, scenGridAxis]
  );

  // ---- Greek Analytics (Phase 4.0) ----
  // One memoized calculation consumed by the Greeks tab (and reused by the
  // Scenario tab via the scenario result): LIVE broker-chain Greeks vs
  // MODELLED Black-Scholes Greeks in canonical units. Reuses the same
  // scenarioContext so model inputs (spot, per-leg IV/time, rate, dividend)
  // are identical to the Scenario panel. Analytical only — never touches
  // execution, positions, cash or the journal.
  const greekAnalytics = useMemo(
    () => (legs.length ? calculateStrategyGreeks(legs, scenarioContext, { scenario: {} }) : null),
    [legs, scenarioContext]
  );

  const resetScenario = () => {
    setScenSpotPct(0);
    setScenIvShift(0);
    setScenTimeDays(0);
    setScenRate(0);
    setScenDiv(0);
    setScenGridAxis("spotIv");
  };

  // ---- Paper trading (positions) ----
  const dirOf = (action) => (action === "buy" ? 1 : -1);

  const getCurrentLtp = (position) => {
    const posChain = chainCache[position.expiry];
    if (!posChain) return null;
    const row = posChain.chain.find((r) => r.strike === position.strike);
    if (!row) return null;
    return position.type === "call" ? row.call.ltp : row.put.ltp;
  };

  const executeTradeAll = async () => {
    if (legs.length === 0 || orderInFlightRef.current) return; // no double execution
    orderInFlightRef.current = true;
    setOrderInFlight(true);
    try {
      // Frontend fast-fail pre-checks (the BACKEND is the final authority and
      // re-validates everything at the exact moment of execution).
      const gateMsg = await assertMarketOpen();
      if (gateMsg) {
        alert(gateMsg);
        return;
      }
      const missingAtExecution = missingChainExpiries(legs, chainCache);
      if (missingAtExecution.length > 0) {
        alert(`Required chain data for ${missingAtExecution.join(", ")} is not loaded yet. Paper order was not executed.`);
        return;
      }
      // Submit an idempotent strategy execution. The backend decides the fill
      // prices (from its own chain fetches), position quantities, cash and P&L
      // — the frontend never simulates the fill.
      const order = buildExecutionRequest({
        symbol,
        strategy,
        legs,
        lotSize,
        multiplier,
        startingCapital: paperStartingCapital,
      });
      try {
        await submitPaperExecution(order);
      } catch (e) {
        if (isAuthError(e)) {
          setSessionExpired(true);
          return;
        }
        alert(paperErrorMessage(e));
        return;
      }
      // Success: reload the authoritative state and reset the builder.
      await Promise.all([loadPortfolio(), loadJournal()]);
      setLegs([]);
      setStrategyName(null);
      setStrategyId(newStrategyId());
      setStrategyCreatedAt(new Date().toISOString());
      setStrategySource("custom");
      setReviewOpen(false);
      setShift(0);
      setWidth(0);
      setHedge(0);
      setShowAddLeg(false);
    } finally {
      orderInFlightRef.current = false;
      setOrderInFlight(false);
    }
  };

  // ---- Issue #160: paper AMO queue / cancel ----
  // Switching to AMO freezes a LIMIT price per leg, prefilled from the leg's
  // current chain price so the user edits rather than retypes. Stage 1 AMO is
  // LIMIT-only, so there is no MARKET path here.
  const selectTiming = (timing) => {
    // A different timing is a different ticket: close the open review first, so
    // its confirmation can never run with a timing other than the reviewed one.
    const timingChanged = Boolean(reviewOpen && reviewTiming && timing !== reviewTiming);
    if (timingChanged) {
      setReviewOpen(false);
      setReviewTiming(null);
    }
    setOrderTiming(timing);
    setAmoNotice(
      timingChanged
        ? "Execution timing changed, so the review was closed. Review the ticket again to confirm the new timing."
        : null
    );
    setAmoQueueError(null);
    setAmoCancelError(null);
    if (timing === "amo") {
      // The timing button doubles as the retry affordance: the next session is
      // resolved server-side, so a failed resolution is retried on reselect.
      if (amoSessionError) loadAmoNextSession();
      // No price seeding here — the reconciliation effect is the single seeding
      // path, keyed by leg identity, so a price is never seeded twice nor
      // carried onto a leg it was not entered for.
    }
  };

  // Queue a paper AMO. NOTHING executes here: the backend records the queued
  // order for the next verified session and returns the QUEUED row. Fills,
  // risk revalidation and limit checks all happen later, at that session.
  const queueAmo = async () => {
    if (legs.length === 0 || orderInFlightRef.current) return;
    // Only a review opened FOR AMO timing may queue one: the frozen intent is
    // the sole authority, so a stale panel cannot queue after a timing change.
    if (reviewTiming !== "amo") return;
    // The confirm button lives in the review panel, outside the disabled
    // action row, so the "next session unresolved" gate is re-checked here.
    if (amoBlocked) {
      setAmoQueueError(
        amoBlockedReason || "The next verified session could not be resolved, so no AMO was queued."
      );
      return;
    }
    // Read the frozen prices from the ref (their single source of truth), not
    // the render mirror, so the validated values are exactly the built ones.
    const limits = amoLimitPricesRef.current ?? {};
    // The same predicate the review panel uses to enable this button, so the
    // panel can never offer a queue this check would refuse.
    if (!amoLimitsPresent(legs, limits)) {
      setAmoQueueError("Every leg needs a LIMIT price greater than 0 before an AMO can be queued.");
      return;
    }
    setAmoQueueError(null);
    setAmoNotice(null);
    setAmoCancelError(null);
    orderInFlightRef.current = true;
    setOrderInFlight(true);
    try {
      const amoArgs = {
        symbol,
        strategy,
        legs,
        lotSize,
        multiplier,
        startingCapital: paperStartingCapital,
        limitPrices: limits,
      };
      // Bind the idempotency key to the request's MATERIAL contents, then build
      // the wire request WITH the resolved key: one key-minting path, so no
      // generated id is ever discarded or overwritten after the build. A
      // network retry of this exact ticket reuses the key (the backend replays
      // the first result), but any edit between a failed submit and the retry
      // yields a new signature and therefore a NEW key — the edited ticket can
      // never replay the original AMO.
      const amoKey = amoIdempotencyKey(amoClientOrderIdRef.current, buildAmoRequest(amoArgs));
      amoClientOrderIdRef.current = amoKey;
      const order = buildAmoRequest({ ...amoArgs, clientOrderId: amoKey.id });
      let row;
      try {
        row = await queueAmoOrder(order);
      } catch (e) {
        if (isAuthError(e)) {
          setSessionExpired(true);
          return;
        }
        // A transport failure or a 5xx does not prove nothing was queued: the
        // AMO may already exist server-side. The idempotency key is NOT cleared
        // here — retrying the same unchanged ticket reuses it and the backend
        // replays the first result, while editing the ticket mints a new key.
        setAmoQueueError(amoQueueErrorMessage(e));
        return;
      }
      // A response only establishes a fresh queue with a valid QUEUED status
      // AND the scheduled session; a recognised lifecycle state is a replay.
      const queueOutcome = amoQueueOutcome(row);
      // A replayed client order id returns that AMO in its CURRENT state.
      if (queueOutcome.outcome === "replay") {
        // Nothing failed: the key replayed an existing AMO, so the explanation
        // is an informational notice. Use the same channel as a successful
        // queue — the AMO tab this switches to renders `amoNotice`, not
        // `amoQueueError`, so an error there would be dropped on the way over.
        setAmoNotice(queueOutcome.notice);
        setReviewOpen(false);
        setReviewTiming(null);
        // A new logical order needs a new id: drop the key so this ticket can be
        // submitted again as a fresh AMO. The ticket (legs, strategy) is kept.
        amoClientOrderIdRef.current = null;
        setBuilderTab("amo");
        await loadAmoOrders();
        return;
      }
      if (queueOutcome.outcome === "unconfirmed") {
        // The response established neither a fresh queue nor a known lifecycle
        // state, so the AMO may or may not exist. Keep the idempotency key and
        // the builder ticket: a retry of this same ticket must replay the
        // original id, not mint a duplicate. The refreshed list is evidence to
        // inspect, never proof that the queue succeeded.
        setAmoNotice(queueOutcome.notice);
        setReviewOpen(false);
        setReviewTiming(null);
        setBuilderTab("amo");
        await loadAmoOrders();
        return;
      }
      setAmoNotice(
        `AMO queued in StrikeNova for ${row.session_date}. This is not an exchange order and is never sent to Upstox. It is simulated only at that session, only if the limit conditions hold, may stay unfilled, and expires at that session's close.`
      );
      // The canonical reset, not a second copy of it: the duplicated block here
      // used to leave the dynamic-template state behind, so a queued AMO could
      // resolve a stale template on the next ticket. The AMO-specific cleanup
      // (timing, limit identities/prices, idempotency key, tab, queue refresh)
      // stays below, because none of it is builder state.
      resetBuilderState();
      setOrderTiming("regular");
      setAmoQueueError(null);
      setAmoCancelError(null);
      amoLimitIdentitiesRef.current = {};
      commitAmoLimitPrices({});
      amoClientOrderIdRef.current = null;
      setBuilderTab("amo");
      await loadAmoOrders();
    } finally {
      orderInFlightRef.current = false;
      setOrderInFlight(false);
    }
  };

  // Cancel is only offered for QUEUED. The backend is authoritative: a
  // cancelled AMO can never fill, and PROCESSING rows reject cancellation.
  const cancelAmo = async (amoId) => {
    // Synchronous lock, not the rendered state: a second click (on this card or
    // any other) reaches this check before React has re-rendered the first
    // one's `setAmoCancelInFlight`, and must not start a second request.
    if (amoCancelInFlightRef.current) return;
    if (typeof window !== "undefined" && !window.confirm("Cancel this queued paper AMO? A cancelled AMO never fills.")) return;
    // Acquired only AFTER confirmation: dismissing the dialog leaves no lock.
    // Set before the first await so the whole request is covered.
    amoCancelInFlightRef.current = amoId;
    setAmoCancelInFlight(amoId);
    setAmoCancelError(null);
    try {
      const row = await cancelAmoOrder(amoId);
      setAmoNotice(`AMO for ${row.session_date} cancelled. It will never fill.`);
      await loadAmoOrders();
    } catch (e) {
      if (isAuthError(e)) {
        setSessionExpired(true);
        return;
      }
      setAmoCancelError(
        `Could not cancel this AMO: ${paperErrorMessage(e)} The order was NOT cancelled and may still fill at its session.`
      );
      await loadAmoOrders();
    } finally {
      // Every exit after acquisition releases the lock and the render
      // indicator together: success, API failure, session expiry or an
      // unexpected throw.
      amoCancelInFlightRef.current = null;
      setAmoCancelInFlight(null);
    }
  };

  // ---- Review-before-execution (Phase 1) ----
  // "Trade All" now opens a review panel first; nothing is executed until the
  // user confirms. The final protection stays server-side: `executeTradeAll`
  // re-checks the market at the exact moment of execution, and the backend
  // gate can still reject (with rollback) if the market closes in between.
  const openReview = () => {
    if (legs.length === 0 || orderInFlightRef.current) return;
    if (!validation.valid) return; // issues are already shown under the legs table
    // An AMO is only reviewable against a status VERIFIED as closed right now;
    // an unknown/stale status must not open a review that is already invalid.
    if (orderTiming === "amo" && !amoMarketVerifiedClosed({ marketStatus, marketStatusError })) {
      setAmoQueueError(
        "The market state could not be verified as closed, so this AMO cannot be reviewed right now."
      );
      return;
    }
    setShowAddLeg(false);
    // Every gate above passed, so this is a fresh review: a queue error left
    // over from an earlier ticket no longer describes it. Cleared here — AFTER
    // the gates — so a refused open (e.g. an unverifiable market state) keeps
    // its own explanation on screen instead of wiping it.
    setAmoQueueError(null);
    // Freeze the reviewed timing: confirmation is dispatched from THIS value,
    // never from the still-mutable `orderTiming` selection. The AMO idempotency
    // key is (re)derived in `queueAmo` from the reviewed request's signature, so
    // it can never belong to older contents.
    setReviewTiming(orderTiming === "amo" ? "amo" : "regular");
    setReviewOpen(true);
  };

  const cancelReview = () => {
    setReviewTiming(null);
    setReviewOpen(false);
  };

  // The review panel has ONE confirm action, dispatched from the frozen intent.
  // An AMO review that is no longer valid is refused HERE — it is never routed
  // to `confirmExecute` and never converted into a regular order.
  const executeReviewed = () => {
    if (orderInFlightRef.current) return;
    const { action } = resolveReviewedExecution({ reviewTiming, marketStatus, marketStatusError });
    if (action === "invalidated") {
      // The SAME cleanup the invalidation effect runs, applied here instead of
      // deferred to it: the review is already known invalid, so its panel,
      // timing and frozen limit prices must be cleared now, not on a later
      // render. `invalidateAmoReview` closes the review; `return` keeps the
      // ticket from falling through to either execution handler.
      invalidateAmoReview();
      return;
    }
    // Both handlers are async and normally report their own failures. A
    // rejection that ESCAPES one of them must still be surfaced somewhere
    // visible — never an unhandled rejection in the console, and never a bare
    // log that hides the outcome from the user.
    Promise.resolve(
      dispatchReviewedConfirm({ action }, { queueAmo, confirmExecute })
    ).catch((e) => {
      if (isAuthError(e)) {
        setSessionExpired(true);
        return;
      }
      if (action === "amo") {
        // Same channel as a refused queue: the panel's visible error line.
        setAmoQueueError(amoQueueErrorMessage(e));
        return;
      }
      alert(paperErrorMessage(e));
    });
  };

  // Phase 6.9: V2 execution path — preview → confirm → execute
  // Always sends the preview's resolved values as the confirmation baseline,
  // even for UNCHANGED. The server compares these against the fresh resolution
  // to detect material changes (TOCTOU protection).
  const buildPreviewConfirmation = (previewLegs) => {
    const strikes = {};
    const expiries = {};
    (previewLegs || []).forEach((leg) => {
      strikes[leg.position] = leg.resolved_strike;
      expiries[leg.position] = leg.resolved_expiry;
    });
    return { strikes, expiries };
  };

  const executeWithPreview = async () => {
    if (!dynamicTemplateId || orderInFlightRef.current) return;
    setExecuteConfirmLoading(true);
    try {
      const preview = await executeTemplatePreview(dynamicTemplateId);
      if (preview.status === "FAILED") {
        alert(preview.errors?.join("\n") || "Resolution failed.");
        return;
      }
      // Always build confirmation from preview legs — even UNCHANGED
      const previewConfirmation = buildPreviewConfirmation(preview.legs);

      if (preview.status === "UNCHANGED") {
        // No changes detected — execute with preview values as confirmation baseline
        await doExecuteV2(preview, previewConfirmation);
        return;
      }
      // Changes detected — show confirmation dialog
      setExecutePreviewResult(preview);
      setExecuteConfirmOpen(true);
    } catch (e) {
      if (isAuthError(e)) { setSessionExpired(true); return; }
      alert(paperErrorMessage(e));
    } finally {
      setExecuteConfirmLoading(false);
    }
  };

  const doExecuteV2 = async (preview, confirmed) => {
    // Phase 6.10: reuse the clientOrderId from the current logical execution attempt.
    // This ensures retries use the same idempotency key.
    const clientOrderId = currentClientOrderIdRef.current;
    try {
      await executeTemplate(dynamicTemplateId, {
        client_order_id: clientOrderId,
        starting_capital: paperStartingCapital,
        confirmed_strikes: confirmed.strikes || null,
        confirmed_expiries: confirmed.expiries || null,
      });
    } catch (e) {
      if (isAuthError(e)) { setSessionExpired(true); return; }
      // Phase 6.10: preserve execution context for retry, close stale dialog
      setLastFailedExecution({ preview, confirmed, clientOrderId });
      setExecuteConfirmOpen(false);
      setExecutePreviewResult(null);
      alert(paperErrorMessage(e));
      return;
    }
    await Promise.all([loadPortfolio(), loadJournal()]);
    setLastFailedExecution(null);
    resetBuilderState();
    setExecuteConfirmOpen(false);
    setExecutePreviewResult(null);
  };

  // Phase 6.10: retry failed V2 execution with the SAME clientOrderId
  const retryExecuteV2 = async () => {
    if (!lastFailedExecution || orderInFlightRef.current) return;
    const { preview, confirmed, clientOrderId } = lastFailedExecution;
    currentClientOrderIdRef.current = clientOrderId;
    setLastFailedExecution(null);
    orderInFlightRef.current = true;
    setOrderInFlight(true);
    try {
      await doExecuteV2(preview, confirmed);
    } finally {
      orderInFlightRef.current = false;
      setOrderInFlight(false);
    }
  };

  const confirmExecute = async () => {
    if (orderInFlightRef.current) return;
    // An AMO-reviewed ticket must never fall through to immediate execution:
    // the panel dispatches by frozen intent, and this guard refuses it even if
    // some other caller tries. A new review is required to trade immediately.
    if (reviewTiming === "amo") return;
    // V2 dynamic templates go through the preview → confirm → execute path
    if (dynamicTemplateId) {
      // Phase 6.10: generate clientOrderId ONCE per logical execution attempt.
      // Retries within the same attempt reuse this ID for idempotency.
      currentClientOrderIdRef.current = `exec-${dynamicTemplateId}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
      setLastFailedExecution(null);
      orderInFlightRef.current = true;
      setOrderInFlight(true);
      try {
        const gateMsg = await assertMarketOpen();
        if (gateMsg) { alert(gateMsg); return; }
        await executeWithPreview();
      } finally {
        orderInFlightRef.current = false;
        setOrderInFlight(false);
      }
      return;
    }
    // V1 and custom legs go through the existing path
    await executeTradeAll();
  };

  const resetBuilderState = () => {
    setLegs([]);
    setStrategyName(null);
    setStrategyId(newStrategyId());
    setStrategyCreatedAt(new Date().toISOString());
    setStrategySource("custom");
    setReviewOpen(false);
    setReviewTiming(null);
    setShift(0);
    setWidth(0);
    setHedge(0);
    setShowAddLeg(false);
    setDynamicTemplateId(null);
    setDynamicResolution(null);
    setDynamicResolutionSnapshot(null);
    setDynamicResolutionError(null);
  };

  const closePosition = async (id, qty) => {
    const position = paperPositions.find((p) => p.positionId === id || p.id === id);
    if (!position || orderInFlightRef.current) return; // no double execution
    orderInFlightRef.current = true;
    setOrderInFlight(true);
    try {
      const requestedQty = qty ?? exitQtyMap[position.positionId] ?? position.qty;
      const check = validateExitQuantity(position, requestedQty);
      if (!check.ok) {
        alert(check.error);
        return;
      }
      // Exits go through the same market-hours gate (re-checked at execution
      // time); the backend validates and fills at its own market price.
      const gateMsg = await assertMarketOpen();
      if (gateMsg) {
        alert(gateMsg);
        return;
      }
      try {
        await exitPaperPosition(position.positionId, buildExitRequest(requestedQty));
      } catch (e) {
        if (isAuthError(e)) {
          setSessionExpired(true);
          return;
        }
        alert(paperErrorMessage(e));
        return;
      }
      // Success: reload the authoritative portfolio + journal.
      await Promise.all([loadPortfolio(), loadJournal()]);
    } finally {
      orderInFlightRef.current = false;
      setOrderInFlight(false);
    }
  };

  // ---- Phase 5.2: bulk exit (EXIT STRATEGY / EXIT ALL) ----
  // The backend owns the operation (validates everything up front, one
  // transaction, idempotent per key). The UI only opens a confirmation
  // dialog, shows the EXITING… state, and mirrors the server result.
  const openExitStrategy = (group) => {
    if (bulkInFlightRef.current || orderInFlightRef.current) return;
    setBulkResult(null);
    setBulkError(null);
    setBulkExitModal({ kind: "STRATEGY", target: group });
  };

  const openExitAll = () => {
    if (bulkInFlightRef.current || orderInFlightRef.current) return;
    if (positionsWithLtp.length === 0) return; // empty state: no API call
    setBulkResult(null);
    setBulkError(null);
    setBulkExitModal({ kind: "ACCOUNT", target: null });
  };

  const cancelBulkExit = () => {
    if (bulkBusy) return; // never cancel mid-execution
    setBulkExitModal(null);
    setBulkError(null);
  };

  const confirmBulkExit = async () => {
    if (!bulkExitModal || bulkInFlightRef.current || orderInFlightRef.current) return;
    bulkInFlightRef.current = true;
    setBulkBusy(true);
    setBulkError(null);
    try {
      const gateMsg = await assertMarketOpen(); // re-checked at execution time
      if (gateMsg) {
        setBulkError(gateMsg);
        return;
      }
      const kind = bulkExitModal.kind;
      const request = buildBulkExitRequest(kind === "STRATEGY" ? "exit-strat" : "exit-all");
      try {
        const result =
          kind === "STRATEGY"
            ? await exitPaperStrategy(bulkExitModal.target.executionId, request)
            : await exitAllPaperPositions(request);
        setBulkResult(bulkExitDisplay(result));
      } catch (e) {
        if (isAuthError(e)) {
          setSessionExpired(true);
          return;
        }
        setBulkError(paperErrorMessage(e));
        return;
      }
      setBulkExitModal(null);
      // Refresh the authoritative state: portfolio, positions, analytics,
      // capital, journal — all from the existing server endpoints.
      await Promise.all([loadPortfolio(), loadJournal()]);
    } finally {
      bulkInFlightRef.current = false;
      setBulkBusy(false);
    }
  };

  const resetPaperPortfolio = async () => {
    if (!window.confirm("Reset your paper portfolio? This clears all open positions and trade history.")) return;
    try {
      const port = await apiResetPaperPortfolio();
      setPortfolio(port);
      const summary = portfolioDisplay(port);
      setPaperStartingCapital(summary.startingCash);
      setPaperCash(summary.availableCash ?? summary.startingCash);
      setPaperPositions([]);
      setExitQtyMap({});
      try {
        setAnalytics(await getPaperAnalytics());
        setAnalyticsError(null);
      } catch (e) {
        setAnalyticsError(paperErrorMessage(e));
      }
      loadJournal();
    } catch (e) {
      alert(paperErrorMessage(e));
    }
  };

  // Marks come from the existing chain cache (the platform market-data path);
  // everything else (qty, avg entry, realized, cash) is the backend's state.
  // Phase 5.2.1: the position LTP is a TRADABLE option price, so it is
  // normalized to the NIFTY ₹0.05 tick (roundOptionPrice) — the same
  // boundary the backend uses for fills. The raw broker LTP stays available
  // as `rawLtp` (analytics/display never overwrite the raw market value).
  const positionsWithLtp = paperPositions.map((p) => {
    const rawLtp = getCurrentLtp(p);
    const currentLtp = rawLtp == null ? null : roundOptionPrice(rawLtp, NIFTY_OPTION_TICK_SIZE);
    return { ...p, currentLtp, rawLtp, unrealizedPnl: markUnrealizedPnl(p, currentLtp) };
  });
  // Phase 5.2: open positions grouped by strategy execution — one EXIT
  // STRATEGY per group (standalone positions form a group without a button).
  const openGroups = useMemo(() => openStrategyGroups(positionsWithLtp), [positionsWithLtp]);
  // Phase 5.2.1: strategy filter — null = ALL OPEN POSITIONS. The filter is
  // built dynamically from the open strategy executions and matches by
  // strategy_execution_id (never by name string / symbol / strike).
  const [strategyFilter, setStrategyFilter] = useState(null);
  const strategyFilters = useMemo(() => strategyFilterOptions(positionsWithLtp), [positionsWithLtp]);
  const visiblePositions = useMemo(
    () => filterPositionsByStrategy(positionsWithLtp, strategyFilter),
    [positionsWithLtp, strategyFilter]
  );
  const visibleGroups = useMemo(() => openStrategyGroups(visiblePositions), [visiblePositions]);
  // If the selected strategy execution fully closes (or is reset), drop the
  // stale filter back to ALL OPEN POSITIONS instead of showing an empty list.
  useEffect(() => {
    if (strategyFilter != null && !strategyFilters.some((o) => o.executionId === strategyFilter)) {
      setStrategyFilter(null);
    }
  }, [strategyFilters, strategyFilter]);
  const totalUnrealized = positionsWithLtp.reduce((sum, p) => sum + (p.unrealizedPnl ?? 0), 0);
  const equity = paperCash + positionsWithLtp.reduce((sum, p) => (p.currentLtp == null ? sum : sum + dirOf(p.action) * p.currentLtp * p.lotSize * p.qty), 0);
  const totalPnl = equity - paperStartingCapital;
  // Realized P&L is server-authoritative (summed over the user's positions).
  const totalRealized = portfolioDisplay(portfolio).realizedPnl ?? paperHistory.reduce((sum, h) => sum + (h.realizedPnl ?? 0), 0);
  const perStrategy = useMemo(() => strategyStats(paperHistory), [paperHistory]);

  // Record an equity snapshot (at most one per minute, market hours only) while
  // data is live. Off-market the chain is frozen, so points would only draw a
  // flat line; skipping unchanged values also keeps holiday sessions clean.
  useEffect(() => {
    if (!primaryChain) return;
    if (!isWithinMarketHours(new Date())) return;
    setEquityHistory((prev) =>
      recordEquityPoint(prev, Math.round(equity), Date.now(), 500, 60000, { skipFlat: true })
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [primaryChain]);

  const exportHistoryCsv = () => {
    const blob = new Blob([historyToCsv(paperHistory)], { type: "text/csv" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `paper-trades-${new Date().toISOString().slice(0, 10)}.csv`;
    a.click();
    URL.revokeObjectURL(url);
  };

  // ---- Leg editing helpers (pure domain logic lives in lib/strategy) ----
  const addLegFromChain = (type, strike) => {
    const price = priceForLeg(chainCtx, type, strike, expiry);
    markStrategyEdited();
    setLegs((prev) => addLeg(prev, makeLeg({ type, strike, action: "buy", qty: 1, expiry, price: price ?? 0 })));
  };

  const updateLeg = (id, patch) => {
    markStrategyEdited();
    setLegs((prev) => updateLegIn(prev, id, patch));
  };

  const removeLeg = (id) => {
    markStrategyEdited();
    setLegs((prev) => removeLegFrom(prev, id));
  };

  const duplicateLeg = (id) => {
    markStrategyEdited();
    setLegs((prev) => duplicateLegIn(prev, id));
  };

  const reverseLeg = (id) => {
    markStrategyEdited();
    setLegs((prev) => reverseLegIn(prev, id));
  };

  const resetLegPrices = () => setLegs((prev) => refreshLegPrices(prev, chainCtx));

  const changeLegStrike = (id, direction) => {
    markStrategyEdited();
    setLegs((prev) => changeLegStrikeIn(prev, id, direction, chainCtx));
  };

  // Expiry change: preserve every other leg property, refresh the premium only
  // when the target expiry's chain is loaded (the fresh-chain effect re-prices
  // it automatically the moment that chain arrives).
  const changeLegExpiry = (id, newExpiry) => {
    markStrategyEdited();
    setLegs((prev) => changeLegExpiryIn(prev, id, newExpiry, chainCtx));
    if (!chainCache[newExpiry]) loadChain(newExpiry);
  };

  const loadStrategy = (strategyDef) => {
    if (!primaryChain) return;
    // Multi-expiry strategies (calendar / diagonal) need the other expiries'
    // chains too; buildStrategyContext maps every fetched expiry to its
    // strike->row map.
    const ctx = buildStrategyContext({ strikes: strikesSorted, atmIndex, chainByStrike, expiry, expiries, chainCache });
    setLegs(strategyDef.build(ctx));
    setStrategyName(strategyDef.name);
    setStrategyId(newStrategyId());
    setStrategyCreatedAt(new Date().toISOString());
    setStrategySource("template");
    setReviewOpen(false);
    setShift(0);
    setWidth(0);
    setHedge(0);
    setShowAddLeg(false);
  };

  // ---- Strategy adjustment tools (Shift / Width / Hedge) ----
  // The transformation math lives in lib/strategy/strategy.js; these
  // handlers only apply the results to state.
  const resetAdjustments = () => {
    setShift(0);
    setWidth(0);
    setHedge(0);
  };

  const applyShift = (delta) => {
    setLegs((prev) => shiftLegs(prev, delta, chainCtx));
    setShift((s) => s + delta);
    markStrategyEdited();
  };

  const applyWidth = (delta) => {
    setLegs((prev) => widenLegs(prev, delta, chainCtx));
    setWidth((w) => w + delta);
    markStrategyEdited();
  };

  const applyHedge = (delta) => {
    const nextHedge = Math.max(0, hedge + delta);
    if (nextHedge === hedge) return;
    if (delta > 0) {
      // Add a protective long OTM leg, alternating call/put sides and creeping
      // further OTM with each level (see buildHedgeLeg in lib/strategy).
      const leg = buildHedgeLeg(nextHedge, chainCtx);
      if (!leg) return;
      setLegs((prev) => addHedgeLeg(prev, nextHedge, chainCtx));
    } else {
      setLegs((prev) => removeLastHedgeLeg(prev));
    }
    setHedge(nextHedge);
    markStrategyEdited();
  };

  // ---- Draft portfolios & saved strategies ----
  const addCustomLeg = ({ action, type, strike, qty, price }) => {
    if (!validateLeg({ type, action, strike, qty, price, expiry }).valid) return;
    markStrategyEdited();
    setLegs((prev) => addLeg(prev, makeLeg({ type, strike, action, qty, expiry, price })));
    setShowAddLeg(false);
  };

  const saveDraft = () => {
    if (legs.length === 0) return;
    const suggested = strategyName ?? `Draft ${drafts.length + 1}`;
    const name = window.prompt("Name this draft portfolio:", suggested);
    if (name === null) return;
    const now = new Date().toISOString();
    setDrafts((prev) => [
      {
        id: `draft-${Date.now()}`,
        name: name.trim() || suggested,
        symbol,
        expiry,
        legs: legs.map((l) => ({ ...l })),
        source: strategySource,
        strategyId,
        createdAt: now,
        updatedAt: now,
      },
      ...prev,
    ]);
  };

  const deleteDraft = (id) => setDrafts((prev) => prev.filter((d) => d.id !== id));

  const loadDraft = (d) => {
    const sameSymbol = (d.symbol ?? "NIFTY") === symbol;
    setStrategyName(d.name ?? null);
    setStrategySource("draft");
    setStrategyId(newStrategyId());
    setStrategyCreatedAt(new Date().toISOString());
    setReviewOpen(false);
    resetAdjustments();
    setShowAddLeg(false);
    if (sameSymbol) {
      setLegs(d.legs.map((l) => ({ ...l })));
      setExpiry(d.expiry ?? null);
      if (d.expiry && !chainCache[d.expiry]) loadChain(d.expiry);
    } else {
      // The symbol-change effect resets the builder; re-apply the draft's legs
      // after it has run.
      setSymbol(d.symbol ?? "NIFTY");
      setTimeout(() => {
        setLegs(d.legs.map((l) => ({ ...l })));
        setExpiry(d.expiry ?? null);
        if (d.expiry && !chainCache[d.expiry]) loadChain(d.expiry);
      }, 0);
    }
  };

  // ---- Phase 6.7: My Strategies CRUD ----

  // Phase 6.8E: resolve a dynamic template against live broker data
  const reEvaluateDynamicTemplate = useCallback(async (templateId) => {
    if (!templateId) return;
    setDynamicResolutionLoading(true);
    setDynamicResolutionError(null);
    try {
      const result = await resolveTemplateLegs(templateId);
      // Snapshot the previous resolution for change detection
      setDynamicResolutionSnapshot((prev) => (prev ? JSON.parse(JSON.stringify(prev)) : null));
      setDynamicResolution(result);
    } catch (e) {
      setDynamicResolutionError(e.response?.data?.detail || e.message || "Resolution failed");
    } finally {
      setDynamicResolutionLoading(false);
    }
  }, []);

  const loadTemplateIntoBuilder = (template) => {
    setLegs(templateToFrontendLegs(template));
    setStrategyName(template.name);
    setStrategyId(newStrategyId());
    setStrategyCreatedAt(new Date().toISOString());
    setStrategySource("template");
    setReviewOpen(false);
    resetAdjustments();
    setShowAddLeg(false);
    // Phase 6.8E: track dynamic template and auto-resolve
    const isDynamicTemplate = template.legs?.some((l) => l.formula_version === 2);
    if (isDynamicTemplate) {
      setDynamicTemplateId(template.id);
      setDynamicResolution(null);
      setDynamicResolutionSnapshot(null);
      setDynamicResolutionError(null);
      // Auto-resolve after state settles
      setTimeout(() => reEvaluateDynamicTemplate(template.id), 0);
    } else {
      setDynamicTemplateId(null);
      setDynamicResolution(null);
      setDynamicResolutionSnapshot(null);
      setDynamicResolutionError(null);
    }
    // Switch symbol if the template uses a different one
    if (template.symbol && template.symbol !== symbol) {
      setSymbol(template.symbol);
    }
    // Load the expiry from the first leg if available
    const firstExpiry = template.legs?.[0]?.expiry;
    if (firstExpiry && firstExpiry !== expiry) {
      setExpiry(firstExpiry);
      if (!chainCache[firstExpiry]) loadChain(firstExpiry);
    }
  };

  const saveAsTemplate = async () => {
    if (legs.length === 0) return;
    const suggested = strategyName ?? `My Strategy`;
    const name = window.prompt("Save as strategy template:", suggested);
    if (name === null || !name.trim()) return;
    try {
      const payload = frontendLegsToTemplatePayload(name.trim(), symbol, legs);
      await createStrategyTemplate(payload);
      await loadMyTemplates();
    } catch (e) {
      const msg = e.response?.data?.detail || e.message || "Failed to save template";
      if (e.response?.status === 409) {
        window.alert("A template with this name already exists. Please choose a different name.");
      } else {
        window.alert(msg);
      }
    }
  };

  const renameTemplate = async (templateId) => {
    if (!renameValue.trim()) return;
    try {
      await updateStrategyTemplate(templateId, { name: renameValue.trim() });
      setRenameDialogTemplateId(null);
      setRenameValue("");
      await loadMyTemplates();
    } catch (e) {
      const msg = e.response?.data?.detail || e.message || "Failed to rename";
      if (e.response?.status === 409) {
        window.alert("A template with this name already exists.");
      } else {
        window.alert(msg);
      }
    }
  };

  const duplicateTemplate = async (templateId, currentName) => {
    const newName = window.prompt("Duplicate as:", `${currentName} (copy)`);
    if (newName === null || !newName.trim()) return;
    try {
      await duplicateStrategyTemplate(templateId, newName.trim());
      await loadMyTemplates();
    } catch (e) {
      const msg = e.response?.data?.detail || e.message || "Failed to duplicate";
      if (e.response?.status === 409) {
        window.alert("A template with this name already exists.");
      } else {
        window.alert(msg);
      }
    }
  };

  const confirmDeleteTemplate = async (templateId) => {
    try {
      await deleteStrategyTemplate(templateId);
      setDeleteConfirmId(null);
      await loadMyTemplates();
    } catch (e) {
      window.alert(e.response?.data?.detail || e.message || "Failed to delete");
    }
  };



  // ---- Zone C · Journal rendered by JournalPanel ----

  // ---- Render ----
  if (loggedIn === null) return <Centered>Checking login…</Centered>;
  if (error && loggedIn === false) return <Centered>Something went wrong: {error}</Centered>;
  if (loggedIn === false)
    return (
      <Centered>
        Not logged in.{" "}
        <a href="/" style={{ color: C.gold }}>
          Go back and log in
        </a>
        .
      </Centered>
    );
  if (sessionExpired) return <SessionExpired />;

  const panel = { background: C.surface, border: `1px solid ${C.border}`, borderRadius: 10, padding: 14, minWidth: 0 };
  const popover = {
    position: "absolute",
    right: 0,
    top: "calc(100% + 8px)",
    zIndex: 60,
    background: "#0F131B",
    border: `1px solid ${C.border}`,
    borderRadius: 10,
    boxShadow: "0 18px 50px rgba(0,0,0,0.55)",
    padding: "12px 14px",
    minWidth: 280,
  };
  const headerBtn = {
    fontSize: 11.5,
    color: C.text,
    background: C.surface2,
    border: `1px solid ${C.border}`,
    borderRadius: 7,
    padding: "6px 12px",
    cursor: "pointer",
  };
  const tabBtn = (active) => ({
    fontSize: 10.5,
    padding: "5px 11px",
    borderRadius: 6,
    border: `1px solid ${active ? C.gold : "transparent"}`,
    background: active ? "rgba(201,161,90,0.1)" : "transparent",
    color: active ? C.gold : C.muted,
    cursor: "pointer",
    fontWeight: active ? 700 : 400,
  });
  const badge = (label, color, bg, bd) => ({
    padding: "2px 10px",
    borderRadius: 999,
    fontSize: 10.5,
    fontWeight: 700,
    letterSpacing: 0.5,
    color,
    background: bg,
    border: `1px solid ${bd}`,
  });
  // Loading / unknown is treated conservatively as closed for button visuals;
  // the execution gate re-validates live and is the real source of truth.
  const marketNotOpen = marketStatus ? marketStatus.status !== "open" : true;
  // AMO timing is offered only on the SAME verified-closed status `openReview`
  // demands: an `unknown`/missing/errored market read is not closed, so it must
  // not offer an AMO the review gate would then refuse. The browser clock is
  // never the authority here.
  const amoOffered = amoMarketVerifiedClosed({ marketStatus, marketStatusError });
  // Issue #160: an AMO is explicitly for when the market is closed, so the
  // market-hours gate must NOT block it. It is blocked instead when the next
  // verified session cannot be resolved (calendar coverage fails closed).
  const amoBlocked = orderTiming === "amo" && (!!amoSessionError || !amoSession);
  const amoBlockedReason =
    orderTiming === "amo"
      ? amoSessionError || "Checking the next verified session…"
      : null;
  const orderGateClosed = orderTiming === "amo" ? amoBlocked : marketNotOpen;
  const orderGateReason = orderTiming === "amo" ? amoBlockedReason : MARKET_CLOSED_MSG;
  // Button copy is derived in priority order instead of a 4-level nested
  // ternary: in-flight wins, then an open review, then the gate, then timing.
  let orderActionLabel = orderTiming === "amo" ? "Review & Schedule" : "Review & Trade";
  if (reviewOpen) orderActionLabel = "In Review";
  if (orderInFlight) orderActionLabel = orderTiming === "amo" ? "Queuing…" : "Placing…";

  let orderActionTitle =
    orderTiming === "amo"
      ? "Review the LIMIT prices before queuing this paper AMO for the next verified session"
      : "Review the strategy before executing all legs as a paper trade";
  if (orderGateClosed) orderActionTitle = orderGateReason;
  if (reviewOpen) orderActionTitle = "Review is open — confirm or cancel in the review panel below";
  if (orderInFlight) orderActionTitle = orderTiming === "amo" ? "Queuing the paper AMO…" : "Processing order…";
  // Named button state rather than repeated nested ternaries: `actionBusy`
  // means there is nothing to click right now, while a closed gate is a
  // refusal the user can read from the title.
  const actionBusy = orderInFlight || reviewOpen;
  const actionLocked = actionBusy || orderGateClosed;
  // Price provenance: quotes are only ever labeled "live" while the market
  // is verified open; otherwise the UI shows last-available (closing) prices.
  const priceLive = marketStatus?.status === "open";
  const eqLast = equityHistory.length ? equityHistory[equityHistory.length - 1].equity : null;
  const eqColor = eqLast != null ? (eqLast >= paperStartingCapital ? C.green : C.red) : C.gold;
  const eqDelta = eqLast != null ? eqLast - paperStartingCapital : null;

  const columnScroll = {
    minWidth: 0,
    display: "flex",
    flexDirection: "column",
    gap: 14,
    height: isMobile ? "auto" : "100%",
    overflowY: isMobile ? "visible" : "auto",
    paddingRight: isMobile ? 0 : 4,
    paddingBottom: isMobile ? 0 : 2,
  };

  return (
    <div style={{ padding: isMobile ? 10 : 16 }}>
      <TopNav active="paper" />
      <style>{`
        .paper-row:hover { background: rgba(201,161,90,0.05); }
        .od-scroll::-webkit-scrollbar { width: 8px; height: 8px; }
        .od-scroll::-webkit-scrollbar-thumb { background: #242B3A; border-radius: 4px; }
        .od-scroll::-webkit-scrollbar-track { background: transparent; }
      `}</style>

      {/* ---------- Terminal header bar ---------- */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 12,
          flexWrap: "wrap",
          background: C.surface,
          border: `1px solid ${C.border}`,
          borderRadius: 10,
          padding: "10px 14px",
          marginBottom: 14,
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
          <span style={{ fontSize: fluid(13, 15), fontWeight: 800, letterSpacing: 0.5 }}>
            📊 <span style={{ color: C.gold }}>{symbol}</span>
          </span>
          {spot != null && (
            <>
              <span style={{ fontSize: fluid(13, 16), fontWeight: 700, fontVariantNumeric: "tabular-nums" }}>{fmtIN(spot, 2)}</span>
              <span
                title={priceLive ? "Live market price" : marketStatus?.status === "closed" ? "Last traded / closing price — market closed" : "Price provenance unverified — not live"}
                style={{
                  ...badge(
                    priceModeLabel(marketStatus?.status),
                    priceLive ? C.green : C.muted,
                    priceLive ? "rgba(68,201,134,0.1)" : "rgba(136,146,166,0.1)",
                    priceLive ? "rgba(68,201,134,0.35)" : "rgba(136,146,166,0.35)"
                  ),
                  fontFamily: "monospace",
                }}
              >
                {priceModeLabel(marketStatus?.status)}
              </span>
            </>
          )}
          {spotChg != null && (
            <span style={{ fontSize: 11.5, fontWeight: 700, color: spotChg >= 0 ? C.green : C.red, fontVariantNumeric: "tabular-nums" }}>
              {spotChg >= 0 ? "▲" : "▼"} {Math.abs(spotChg).toFixed(2)}% <span style={{ color: C.faint, fontWeight: 400 }}>session</span>
            </span>
          )}
          <Badge variant="strategy">SIMULATED</Badge>
          {marketStatus ? (
            <Badge
              variant={
                marketStatus.status === "open"
                  ? "positive"
                  : marketStatus.status === "closed"
                    ? "negative"
                    : "warning"
              }
              title={`${marketStatus.message}${marketStatus.tradeDate ? ` · ${marketStatus.tradeDate}` : ""} · segment: ${marketStatus.segment ?? "INDEX_DERIVATIVES"} · session: ${marketStatus.session_state ?? "UNKNOWN"} · source: ${marketStatus.source}${marketStatus.status === "closed" ? " · P&L uses last available prices" : ""}`}
            >
              {sessionStateLabel(marketStatus.session_state) ?? MARKET_STATUS_LABELS[marketStatus.status]}
            </Badge>
          ) : (
            <Badge variant="neutral">⏳ Checking market…</Badge>
          )}
        </div>

        <div style={{ fontSize: 11.5, color: C.muted, letterSpacing: 1.2, textAlign: "center" }}>
          PAPER TRADING PORTFOLIO <span style={{ color: C.gold }}>· SIMULATED MODE</span>
        </div>

        <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
          {/* Funds & Margins */}
          <div style={{ position: "relative" }}>
            <button onClick={() => { setFundsOpen((v) => !v); setSettingsOpen(false); }} style={headerBtn}>
              💵 Funds &amp; Margins
            </button>
            {fundsOpen && (
              <div style={popover}>
                <div style={{ fontSize: 10, letterSpacing: 1, color: C.faint, marginBottom: 8 }}>FUNDS &amp; MARGINS (MTM)</div>
                <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "8px 14px" }}>
                  <Metric label="Starting capital" value={paperStartingCapital} unit="₹" decimals={2} size="sm" />
                  <Metric label="Cash" value={paperCash} unit="₹" decimals={2} size="sm" />
                  <Metric label="Equity (MTM)" value={equity} unit="₹" decimals={2} size="sm" semantic="strategy" />
                  <Metric label="Total P&L" value={totalPnl} unit="₹" decimals={2} size="sm" semantic={totalPnl >= 0 ? "positive" : "negative"} />
                  <Metric label="Unrealized" value={totalUnrealized} unit="₹" decimals={2} size="sm" semantic={totalUnrealized >= 0 ? "positive" : "negative"} />
                  <Metric label="Realized" value={totalRealized} unit="₹" decimals={2} size="sm" semantic={totalRealized >= 0 ? "positive" : "negative"} />
                  <Metric label="Win rate" value={journal?.stats.closed_trades ? `${(journal.stats.win_rate * 100).toFixed(1)}%` : "—"} size="sm" />
                  <Metric label="Profit factor" value={journal?.stats.profit_factor != null ? journal.stats.profit_factor.toFixed(2) : "—"} size="sm" />
                </div>
              </div>
            )}
          </div>

          {/* Settings */}
          <div style={{ position: "relative" }}>
            <button onClick={() => { setSettingsOpen((v) => !v); setFundsOpen(false); }} style={headerBtn}>
              ⚙️ Settings
            </button>
            {settingsOpen && (
              <div style={popover}>
                <div style={{ fontSize: 10, letterSpacing: 1, color: C.faint, marginBottom: 8 }}>SETTINGS &amp; RESETS</div>
                <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                  <button
                    onClick={resetPaperPortfolio}
                    style={{ fontSize: 11.5, color: C.red, background: "rgba(225,82,82,0.08)", border: "1px solid rgba(225,82,82,0.35)", borderRadius: 6, padding: "8px 10px", cursor: "pointer" }}
                  >
                    Reset Paper Portfolio
                  </button>
                  <button
                    onClick={exportHistoryCsv}
                    style={{ fontSize: 11.5, color: C.gold, background: "none", border: `1px solid ${C.border}`, borderRadius: 6, padding: "8px 10px", cursor: "pointer" }}
                  >
                    Export Trades CSV
                  </button>
                </div>
              </div>
            )}
          </div>

          <span style={{ fontSize: fluid(12, 14) }}>
            <span style={{ color: C.faint }}>💵 </span>
            <span style={{ color: C.gold, fontWeight: 700 }}>₹{fmtIN(equity, 2)}</span>
          </span>
        </div>
      </div>

      {/* Phase 5.1: portfolio & journal analytics (server-authoritative) */}
      <PortfolioAnalyticsPanel
        analytics={analytics}
        positionsWithLtp={positionsWithLtp}
        capital={capital}
        loading={portfolio === null && !portfolioError}
        error={analyticsError}
      />

      {/* Phase 6.0: capital & margin foundation (server-authoritative) */}
      <CapitalPanel
        capital={capital}
        loading={capital === null && !portfolioError}
        error={capitalError}
      />

      {/* Phase 6.4.1: broker connection & profile diagnostics (read-only).
          Consumes the ALREADY-FETCHED capital / market-status / chain state
          plus its own profile endpoint; the diagnostics layer never
          duplicates network calls. Manual refresh bypasses the backend
          user-scoped TTL cache. */}
      <BrokerConnectionPanel
        profile={brokerProfile}
        capital={capital}
        marketStatus={marketStatus}
        optionChain={optionChainDiagnosticInput}
        loading={brokerProfileLoading}
        error={brokerProfileError}
        onRefresh={() => loadBrokerProfile(true)}
      />

      {/* Phase 5.2: bulk-exit confirmation modal (fixed overlay) */}
      <BulkExitModal
        kind={bulkExitModal?.kind ?? null}
        target={bulkExitModal?.target ?? null}
        accountStats={{ openPositions: positionsWithLtp.length, openStrategies: openGroups.filter((g) => g.isStrategy).length }}
        busy={bulkBusy}
        error={bulkError}
        onCancel={cancelBulkExit}
        onConfirm={confirmBulkExit}
      />

      {!primaryChain ? (
        <Centered>Loading chain…</Centered>
      ) : (
        /* ============ OUTER 40 / 60 SPLIT (independent column scroll) ============ */
        <div
          className="od-scroll"
          style={{
            display: "grid",
            gridTemplateColumns: isMobile ? "1fr" : "4fr 6fr",
            gap: 14,
            alignItems: "stretch",
            height: isMobile ? "auto" : "calc(100vh - 178px)",
            minHeight: isMobile ? 0 : 520,
          }}
        >
          {/* ================= ZONE A · CONTROL SIDEBAR (40%) ================= */}
          <aside style={columnScroll}>
            {/* ---------- New Strategy builder ---------- */}
            <div style={panel}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 10, flexWrap: "wrap", gap: 6 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                  <span
                    style={{
                      width: 26,
                      height: 26,
                      borderRadius: 8,
                      background: "rgba(201,161,90,0.12)",
                      border: "1px solid rgba(201,161,90,0.4)",
                      color: C.gold,
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "center",
                      fontSize: 14,
                      fontWeight: 800,
                      lineHeight: 1,
                      flexShrink: 0,
                    }}
                  >
                    🛠️
                  </span>
                  <div>
                    <div style={{ fontSize: fluid(12, 14), fontWeight: 800, letterSpacing: 0.8, color: C.text }}>NEW STRATEGY BUILDER</div>
                    <div style={{ fontSize: 10, color: C.faint, letterSpacing: 0.4 }}>build legs from the live chain</div>
                  </div>
                </div>
                <div style={{ display: "flex", gap: 10, alignItems: "center" }}>
                  <button onClick={resetLegPrices} style={{ fontSize: 11, color: C.gold, background: "none", border: "none", cursor: "pointer" }}>
                    ↻ Reset Prices
                  </button>
                  <button onClick={() => { setLegs([]); resetAdjustments(); setShowAddLeg(false); }} style={{ fontSize: 11, color: C.muted, background: "none", border: "none", cursor: "pointer" }}>
                    Clear Trades
                  </button>
                </div>
              </div>

              <SymbolTabs symbol={symbol} onChange={setSymbol} />
              <div style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 10, flexWrap: "wrap" }}>
                <select
                  value={expiry ?? ""}
                  onChange={(e) => setExpiry(e.target.value)}
                  style={{ background: C.surface2, color: C.text, border: `1px solid ${C.border}`, borderRadius: 6, padding: "5px 8px", fontSize: 11.5, flex: 1, minWidth: 120 }}
                >
                  {expiries.map((exp) => (
                    <option key={exp} value={exp}>
                      {exp}
                    </option>
                  ))}
                </select>
                {spot != null && (
                  <span style={{ color: C.muted, fontSize: 12 }}>
                    Spot: <span style={{ color: C.gold, fontWeight: 600 }}>{fmtIN(spot, 2)}</span>
                  </span>
                )}
              </div>
              {error && <div style={{ color: C.red, fontSize: 11.5, marginTop: 8 }}>{error}</div>}

              {/* Legs table */}
              <div style={{ overflowX: "auto", marginTop: 10 }}>
                <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 11 }}>
                  <thead>
                    <tr style={{ color: C.muted, fontSize: 9.5, textAlign: "left" }}>
                      <th style={{ padding: 4 }}>B/S</th>
                      <th style={{ padding: 4 }}>Expiry</th>
                      <th style={{ padding: 4 }}>Strike</th>
                      <th style={{ padding: 4 }}>Type</th>
                      <th style={{ padding: 4 }}>Lots</th>
                      <th style={{ padding: 4 }}>Price</th>
                      <th style={{ padding: 4 }}></th>
                    </tr>
                  </thead>
                  <tbody>
                    {legs.length === 0 ? (
                      <tr>
                        <td colSpan={7} style={{ padding: "14px 4px", color: C.faint, fontSize: 11, lineHeight: 1.5 }}>
                          No legs yet — pick a ready-made strategy below or hit <b>Add / Edit</b> to build one manually.
                        </td>
                      </tr>
                    ) : (
                      legs.map((l) => (
                        <tr key={l.id} style={{ borderTop: `1px solid ${C.border}` }}>
                          <td style={{ padding: 4 }}>
                            <button
                              onClick={() => updateLeg(l.id, { action: l.action === "buy" ? "sell" : "buy" })}
                              title="Toggle buy / sell"
                              style={{
                                background: l.action === "buy" ? C.green : C.red,
                                color: "#0B0E14",
                                border: "none",
                                borderRadius: 4,
                                padding: "2px 7px",
                                fontWeight: 700,
                                cursor: "pointer",
                                fontSize: 10.5,
                              }}
                            >
                              {l.action === "buy" ? "B" : "S"}
                            </button>
                          </td>
                          <td style={{ padding: 4 }}>
                            <select
                              value={l.expiry ?? ""}
                              onChange={(e) => changeLegExpiry(l.id, e.target.value)}
                              style={{ background: C.surface2, color: C.text, border: `1px solid ${C.border}`, borderRadius: 4, padding: "2px 2px", fontSize: 10, width: 74, maxWidth: 74 }}
                            >
                              {expiries.map((exp) => (
                                <option key={exp} value={exp}>
                                  {fmtExpiry(exp)}
                                </option>
                              ))}
                            </select>
                          </td>
                          <td style={{ padding: 4 }}>
                            <div style={{ display: "flex", alignItems: "center", gap: 3 }}>
                              <StepButton onClick={() => changeLegStrike(l.id, -1)}>−</StepButton>
                              <span style={{ minWidth: 44, textAlign: "center", fontVariantNumeric: "tabular-nums" }}>{fmtIN(l.strike)}</span>
                              <StepButton onClick={() => changeLegStrike(l.id, 1)}>+</StepButton>
                            </div>
                          </td>
                          <td style={{ padding: 4 }}>
                            <button
                              onClick={() => updateLeg(l.id, { type: l.type === "call" ? "put" : "call" })}
                              style={{ background: C.surface2, color: C.text, border: `1px solid ${C.border}`, borderRadius: 4, padding: "2px 7px", cursor: "pointer", fontSize: 10.5 }}
                            >
                              {l.type === "call" ? "CE" : "PE"}
                            </button>
                          </td>
                          <td style={{ padding: 4 }}>
                            <div style={{ display: "flex", alignItems: "center", gap: 3 }}>
                              <StepButton onClick={() => updateLeg(l.id, { qty: Math.max(1, l.qty - 1) })}>−</StepButton>
                              <span
                                style={{ minWidth: 18, textAlign: "center" }}
                                title={multiplier > 1 ? `${l.qty} base lots × ${multiplier} multiplier` : undefined}
                              >
                                {l.qty * multiplier}
                              </span>
                              <StepButton onClick={() => updateLeg(l.id, { qty: l.qty + 1 })}>+</StepButton>
                            </div>
                          </td>
                          <td style={{ padding: 4 }}>
                            <input
                              type="number"
                              value={l.price}
                              onChange={(e) => updateLeg(l.id, { price: Number(e.target.value) || 0 })}
                              style={{ width: 54, background: C.surface2, color: C.text, border: `1px solid ${C.border}`, borderRadius: 4, padding: "2px 4px", fontSize: 10.5 }}
                            />
                          </td>
                          <td style={{ padding: 4 }}>
                            <div style={{ display: "flex", alignItems: "center", gap: 2, justifyContent: "flex-end" }}>
                              <button
                                onClick={() => duplicateLeg(l.id)}
                                title="Duplicate leg"
                                style={{ background: "none", border: "none", color: C.faint, cursor: "pointer", fontSize: 12 }}
                              >
                                ⧉
                              </button>
                              <button
                                onClick={() => reverseLeg(l.id)}
                                title={`Reverse leg (${l.action === "buy" ? "BUY" : "SELL"} → ${l.action === "buy" ? "SELL" : "BUY"})`}
                                style={{ background: "none", border: "none", color: C.faint, cursor: "pointer", fontSize: 12 }}
                              >
                                ⇄
                              </button>
                              <button
                                onClick={() => removeLeg(l.id)}
                                title="Remove leg"
                                style={{ background: "none", border: "none", color: C.faint, cursor: "pointer", fontSize: 12 }}
                              >
                                🗑️
                              </button>
                            </div>
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>

              {legs.length > 0 && !validation.valid && (
                <div
                  style={{
                    marginTop: 10,
                    background: "rgba(225,82,82,0.08)",
                    border: "1px solid rgba(225,82,82,0.35)",
                    borderRadius: 8,
                    padding: "8px 10px",
                  }}
                >
                  <div style={{ fontSize: 10, fontWeight: 700, color: C.red, letterSpacing: 0.8, marginBottom: 4 }}>STRATEGY NEEDS ATTENTION</div>
                  {validation.issues.map((msg, i) => (
                    <div key={i} style={{ fontSize: 11, color: C.red, lineHeight: 1.55 }}>
                      {msg}
                    </div>
                  ))}
                </div>
              )}

              {missingRequiredExpiries.length > 0 && (
                <div style={{ marginTop: 10, fontSize: 10.5, color: C.gold, lineHeight: 1.5 }}>
                  ⏳ Loading chain{missingRequiredExpiries.length > 1 ? "s" : ""} for {missingRequiredExpiries.join(", ")} —
                  premiums will refresh automatically when the data arrives.
                </div>
              )}

              {legs.length > 0 && (
                <div style={{ display: "flex", gap: 12, alignItems: "center", marginTop: 10, flexWrap: "wrap" }}>
                  <label style={{ fontSize: 11, color: C.muted, display: "flex", alignItems: "center", gap: 6 }}>
                    ×Multiplier
                    <input
                      type="number"
                      min={1}
                      value={multiplier}
                      onChange={(e) => setMultiplier(Math.max(1, Number(e.target.value) || 1))}
                      style={{ width: 46, background: C.surface2, color: C.text, border: `1px solid ${C.border}`, borderRadius: 4, padding: "2px 4px", fontSize: 10.5 }}
                    />
                  </label>
                  <div style={{ fontSize: 11.5 }}>
                    <span style={{ color: C.faint }}>{netPerLot >= 0 ? "Pay" : "Receive"}: </span>
                    <span style={{ fontWeight: 600 }}>{Math.abs(netPerLot).toFixed(2)}</span>
                  </div>
                  <div style={{ fontSize: 11.5 }}>
                    <span style={{ color: C.faint }}>{netTotal >= 0 ? "Premium Pay" : "Premium Receive"}: </span>
                    <span style={{ fontWeight: 600 }}>₹{fmtIN(Math.abs(netTotal), 2)}</span>
                  </div>
                </div>
              )}

              {/* Strategy adjustment steppers */}
              <div style={{ display: "flex", gap: 8, marginTop: 12, flexWrap: "wrap" }}>
                <StepperRow label="Shift" value={shift} onDec={() => applyShift(-1)} onInc={() => applyShift(1)} title="Move every leg one strike up or down" />
                <StepperRow label="Width" value={width} onDec={() => applyWidth(-1)} onInc={() => applyWidth(1)} title="Push wings away from / pull toward the ATM strike" />
                <StepperRow label="Hedge" value={hedge} onDec={() => applyHedge(-1)} onInc={() => applyHedge(1)} title="Add / remove a protective long OTM leg" />
              </div>

              {/* Issue #160: order TIMING — Regular (execute now) vs AMO (queue
                  for the next verified session). Timing is a separate axis from
                  order type: Stage 1 AMO is LIMIT-only with DAY validity. */}
              {/* Offered while the session says regular execution is
                  unavailable; also rendered whenever AMO timing is already
                  selected, so an unknown/null market status can never hide the
                  selector and strand the user in AMO mode. */}
              {(amoOffered || orderTiming === "amo") && (
              <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap", marginTop: 12 }}>
                <span style={{ fontSize: 9.5, letterSpacing: 1, color: C.faint }}>ORDER TIMING</span>
                {[
                  ["regular", "Regular"],
                  ["amo", "AMO · next session"],
                ].map(([key, label]) => (
                  <button
                    key={key}
                    onClick={() => selectTiming(key)}
                    title={
                      key === "amo"
                        ? "Queue a LIMIT paper AMO for the next verified session — never sent to the exchange"
                        : "Execute now while the market is open"
                    }
                    style={{
                      padding: "4px 12px",
                      borderRadius: 16,
                      fontSize: 11,
                      fontWeight: 700,
                      border: `1px solid ${orderTiming === key ? C.gold : C.border}`,
                      background: orderTiming === key ? "rgba(201,161,90,0.12)" : "transparent",
                      color: orderTiming === key ? C.gold : C.muted,
                      cursor: "pointer",
                    }}
                  >
                    {label}
                  </button>
                ))}
                {orderTiming === "amo" && (
                  <span style={{ fontSize: 10, color: C.faint }}>LIMIT only · DAY validity</span>
                )}
              </div>
              )}

              {orderTiming === "amo" && (
                <div style={{ marginTop: 8, fontSize: 10.5, lineHeight: 1.55, color: C.muted, background: "rgba(201,161,90,0.06)", border: "1px solid rgba(201,161,90,0.3)", borderRadius: 8, padding: "8px 10px" }}>
                  A StrikeNova paper AMO is <b>not an exchange order</b> and is <b>never sent to Upstox</b>. It is queued in StrikeNova and simulated at the next verified session only if the limit conditions hold — it may stay unfilled, and it expires at that session&apos;s close. Prices can gap away from your limit overnight. The simulation prices each leg from the option chain&apos;s <b>last-traded price (LTP)</b>, not from an executable bid/ask quote — the simulated fill price is not a guaranteed executable price.
                </div>
              )}

              {/* The AMO tab renders this same notice; exactly one copy is
                  shown at a time, and the message survives tab navigation. */}
              {amoNotice && builderTab !== "amo" && (
                <div style={{ marginTop: 8, fontSize: 10.5, lineHeight: 1.55, color: C.gold, border: "1px solid rgba(201,161,90,0.45)", borderRadius: 8, padding: "8px 10px" }}>
                  {amoNotice}
                </div>
              )}

              {amoQueueError && (
                <div style={{ marginTop: 8, fontSize: 10.5, lineHeight: 1.55, color: C.red, border: "1px solid rgba(229,90,90,0.45)", borderRadius: 8, padding: "8px 10px" }}>
                  {amoQueueError}
                </div>
              )}

              {/* Action row */}
              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 1.35fr", gap: 8, marginTop: 12 }}>
                <button
                  onClick={() => setShowAddLeg((v) => !v)}
                  style={{
                    fontSize: 11.5,
                    fontWeight: 700,
                    color: showAddLeg ? C.gold : C.text,
                    background: showAddLeg ? "rgba(201,161,90,0.1)" : C.surface2,
                    border: `1px solid ${showAddLeg ? C.gold : C.border}`,
                    borderRadius: 8,
                    padding: "8px 6px",
                    cursor: "pointer",
                  }}
                >
                  {showAddLeg ? "Close" : "Add / Edit"}
                </button>
                <button
                  onClick={saveDraft}
                  title="Save the current legs as a draft portfolio"
                  style={{ fontSize: 11.5, fontWeight: 700, color: C.text, background: C.surface2, border: `1px solid ${C.border}`, borderRadius: 8, padding: "8px 6px", cursor: "pointer" }}
                >
                  Add to Drafts
                </button>
                <button
                  onClick={saveAsTemplate}
                  disabled={legs.length === 0}
                  title={legs.length === 0 ? "Add legs first" : "Save as a reusable strategy template"}
                  style={{
                    fontSize: 11.5,
                    fontWeight: 700,
                    color: legs.length === 0 ? C.faint : C.gold,
                    background: C.surface2,
                    border: `1px solid ${legs.length === 0 ? C.border : C.gold}`,
                    borderRadius: 8,
                    padding: "8px 6px",
                    cursor: legs.length === 0 ? "not-allowed" : "pointer",
                    opacity: legs.length === 0 ? 0.5 : 1,
                  }}
                >
                  Save Template
                </button>
                <button
                  onClick={openReview}
                  disabled={actionLocked}
                  title={orderActionTitle}
                  style={{
                    fontSize: 11.5,
                    fontWeight: 800,
                    color: "#0B0E14",
                    background: C.gold,
                    border: "none",
                    borderRadius: 8,
                    padding: "8px 6px",
                    cursor: actionBusy ? "default" : orderGateClosed ? "not-allowed" : "pointer",
                    opacity: actionLocked ? 0.5 : 1,
                  }}
                >
                  {orderActionLabel}
                </button>
              </div>

              {reviewOpen && legs.length > 0 && (
                <ReviewPanel
                  strategy={strategy}
                  calc={calc}
                  lotSize={lotSize}
                  multiplier={multiplier}
                  structural={validation}
                  execIssues={executionValidation.issues}
                  marketStatus={marketStatus}
                  orderInFlight={orderInFlight}
                  onCancel={cancelReview}
                  onExecute={executeReviewed}
                  timing={reviewPanelTiming(reviewTiming)}
                  amoSession={amoSession}
                  amoSessionError={amoSessionError}
                  amoLimitPrices={amoLimitPrices}
                  onAmoLimitChange={(legId, value) =>
                    commitAmoLimitPrices({ ...amoLimitPricesRef.current, [legId]: value })
                  }
                  queueError={amoQueueError}
                />
              )}

              {showAddLeg && (
                <AddLegForm onAdd={addCustomLeg} chainByStrike={chainByStrike} strikesSorted={strikesSorted} atmIndex={atmIndex} />
              )}
            </div>

            {/* ---------- Lower navigation: ready-made / positions / saved / drafts ---------- */}
            <div style={panel}>
              <div style={{ display: "flex", gap: 6, marginBottom: 10, flexWrap: "wrap", borderBottom: `1px solid ${C.border}`, paddingBottom: 10 }}>
                {[
                  ["ready", "Ready-made"],
                  ["positions", "Positions"],
                  ["saved", "My Strategies"],
                  ["drafts", "Draft Portfolios"],
                  ["amo", "Scheduled AMO"],
                ].map(([key, label]) => (
                  <button key={key} onClick={() => setBuilderTab(key)} style={tabBtn(builderTab === key)}>
                    {label}
                  </button>
                ))}
              </div>

              {/* Ready-made strategies with category filter + thumbnails */}
              {builderTab === "ready" && (
                <>
                  <div style={{ display: "flex", gap: 6, marginBottom: 10, flexWrap: "wrap" }}>
                    {STRATEGY_CATEGORIES.map((cat) => (
                      <button
                        key={cat}
                        onClick={() => setCategory(cat)}
                        style={{
                          padding: "4px 12px",
                          borderRadius: 16,
                          fontSize: 11,
                          border: `1px solid ${category === cat ? C.gold : C.border}`,
                          background: category === cat ? "rgba(201,161,90,0.1)" : "transparent",
                          color: category === cat ? C.gold : C.muted,
                          cursor: "pointer",
                        }}
                      >
                        {cat}
                      </button>
                    ))}
                  </div>
                  <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(132px, 1fr))", gap: 8 }}>
                    {strategiesFor(category).map((s) => (
                      <button
                        key={s.id}
                        onClick={() => loadStrategy(s)}
                        style={{
                          position: "relative",
                          display: "flex",
                          flexDirection: "column",
                          gap: 6,
                          background: C.surface2,
                          border: `1px solid ${C.border}`,
                          borderRadius: 8,
                          padding: "10px 10px 8px",
                          cursor: "pointer",
                          textAlign: "left",
                        }}
                      >
                        <div style={{ width: "100%", flexShrink: 0 }}>
                          <ShapeIcon shape={s.shape} />
                        </div>
                        <span style={{ fontSize: 11.5, fontWeight: 700, color: C.text, lineHeight: 1.25 }}>{s.name}</span>
                        
                      </button>
                    ))}
                  </div>
                </>
              )}

              {/* Open positions quick view */}
              {builderTab === "positions" &&
                (positionsWithLtp.length === 0 ? (
                  <div style={{ fontSize: 11.5, color: C.faint, padding: "8px 0" }}>No open positions. Trade a strategy to see it here.</div>
                ) : (
                  <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                    {positionsWithLtp.map((p) => (
                      <div key={p.id} style={{ background: C.surface2, border: `1px solid ${C.border}`, borderRadius: 8, padding: "8px 10px" }}>
                        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                          <div style={{ minWidth: 0 }}>
                            <div style={{ fontSize: 11.5, fontWeight: 700 }}>
                              <span style={{ color: p.action === "buy" ? C.green : C.red }}>{p.action.toUpperCase()}</span> {p.symbol}{" "}
                              {fmtIN(p.strike)} {p.type === "call" ? "CE" : "PE"}×{p.qty}
                            </div>
                            <div style={{ fontSize: 10, color: C.faint }}>{p.strategyName ?? "Custom"} · {p.expiry}</div>
                          </div>
                          <div style={{ textAlign: "right", flexShrink: 0 }}>
                            <div style={{ fontSize: 11.5, fontWeight: 700, color: p.unrealizedPnl == null ? C.muted : p.unrealizedPnl >= 0 ? C.green : C.red }}>
                              {p.unrealizedPnl == null ? "—" : `${p.unrealizedPnl >= 0 ? "+" : ""}₹${fmtIN(p.unrealizedPnl, 2)}`}
                            </div>
                            <button
                              onClick={() => closePosition(p.id)}
                              disabled={orderInFlight}
                              title={orderInFlight ? "Processing…" : marketNotOpen ? MARKET_CLOSED_MSG : "Close this position at the current LTP"}
                              style={{ fontSize: 10, color: C.text, background: "none", border: `1px solid ${C.border}`, borderRadius: 5, padding: "2px 8px", cursor: orderInFlight ? "progress" : marketNotOpen ? "not-allowed" : "pointer", marginTop: 2, opacity: orderInFlight || marketNotOpen ? 0.5 : 1 }}
                            >
                              Close
                            </button>
                          </div>
                        </div>
                      </div>
                    ))}
                  </div>
                ))}

              {/* Phase 6.7: My Strategies (backend-backed templates) */}
              {builderTab === "saved" && (
                <>
                  <div style={{ display: "flex", gap: 6, marginBottom: 10 }}>
                    <button
                      onClick={saveAsTemplate}
                      disabled={legs.length === 0}
                      title={legs.length === 0 ? "Add legs first" : "Save current builder legs as a reusable template"}
                      style={{
                        fontSize: 11,
                        fontWeight: 700,
                        color: legs.length === 0 ? C.faint : C.gold,
                        background: legs.length === 0 ? "transparent" : "rgba(201,161,90,0.1)",
                        border: `1px solid ${legs.length === 0 ? C.border : C.gold}`,
                        borderRadius: 6,
                        padding: "5px 12px",
                        cursor: legs.length === 0 ? "not-allowed" : "pointer",
                      }}
                    >
                      + Save Current Strategy
                    </button>
                  </div>
                  {myTemplatesLoading ? (
                    <div style={{ fontSize: 11.5, color: C.faint, padding: "8px 0" }}>Loading templates…</div>
                  ) : myTemplatesError ? (
                    <div style={{ fontSize: 11.5, color: C.red, padding: "8px 0" }}>
                      {myTemplatesError}
                      <button onClick={loadMyTemplates} style={{ marginLeft: 8, fontSize: 11, color: C.gold, background: "none", border: `1px solid ${C.border}`, borderRadius: 4, padding: "2px 8px", cursor: "pointer" }}>Retry</button>
                    </div>
                  ) : myTemplates.length === 0 ? (
                    <div style={{ fontSize: 11.5, color: C.faint, padding: "8px 0", lineHeight: 1.5 }}>
                      No saved strategies yet. Build legs in the Strategy Builder and click <b>+ Save Current Strategy</b> to create a reusable template.
                    </div>
                  ) : (
                    <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                      {myTemplates.map((t) => (
                        <div key={t.id} style={{ background: C.surface2, border: `1px solid ${C.border}`, borderRadius: 8, padding: "8px 10px" }}>
                          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                            <div style={{ minWidth: 0, flex: 1 }}>
                              {renameDialogTemplateId === t.id ? (
                                <div style={{ display: "flex", gap: 4, alignItems: "center" }}>
                                  <input
                                    value={renameValue}
                                    onChange={(e) => setRenameValue(e.target.value)}
                                    onKeyDown={(e) => {
                                      if (e.key === "Enter") renameTemplate(t.id);
                                      if (e.key === "Escape") { setRenameDialogTemplateId(null); setRenameValue(""); }
                                    }}
                                    autoFocus
                                    style={{ fontSize: 11.5, fontWeight: 700, background: C.surface, border: `1px solid ${C.gold}`, borderRadius: 4, padding: "2px 6px", color: C.text, width: "100%" }}
                                  />
                                  <button onClick={() => renameTemplate(t.id)} style={{ fontSize: 10, color: C.gold, background: "none", border: "none", cursor: "pointer" }}>✓</button>
                                  <button onClick={() => { setRenameDialogTemplateId(null); setRenameValue(""); }} style={{ fontSize: 10, color: C.red, background: "none", border: "none", cursor: "pointer" }}>✕</button>
                                </div>
                              ) : (
                                <div style={{ fontSize: 11.5, fontWeight: 700, color: C.text }}>{t.name}</div>
                              )}
                              <div style={{ fontSize: 10, color: C.faint, display: "flex", alignItems: "center", gap: 6 }}>
                                {t.symbol} · {legCountLabel(t.legs?.length ?? 0)}
                                {t.legs?.length > 0 && <span> · {legSummary(t.legs)}</span>}
                                {t.legs?.some((l) => l.formula_version === 2) && (
                                  <span style={{ fontSize: 9, color: C.gold, background: "rgba(201,161,90,0.12)", padding: "1px 5px", borderRadius: 3, fontWeight: 600 }}>
                                    DYNAMIC
                                  </span>
                                )}
                              </div>
                            </div>
                            <div style={{ display: "flex", gap: 4, flexShrink: 0 }}>
                              <button
                                onClick={() => { loadTemplateIntoBuilder(t); setBuilderTab("ready"); }}
                                title="Load into Strategy Builder"
                                style={{ fontSize: 10.5, color: C.gold, background: "none", border: `1px solid ${C.border}`, borderRadius: 5, padding: "3px 9px", cursor: "pointer" }}
                              >
                                Load
                              </button>
                              <button
                                onClick={() => { setRenameDialogTemplateId(t.id); setRenameValue(t.name); }}
                                title="Rename"
                                style={{ fontSize: 10.5, color: C.muted, background: "none", border: `1px solid ${C.border}`, borderRadius: 5, padding: "3px 7px", cursor: "pointer" }}
                              >
                                ✏️
                              </button>
                              <button
                                onClick={() => duplicateTemplate(t.id, t.name)}
                                title="Duplicate"
                                style={{ fontSize: 10.5, color: C.muted, background: "none", border: `1px solid ${C.border}`, borderRadius: 5, padding: "3px 7px", cursor: "pointer" }}
                              >
                                📋
                              </button>
                              {deleteConfirmId === t.id ? (
                                <>
                                  <button
                                    onClick={() => confirmDeleteTemplate(t.id)}
                                    title="Confirm delete"
                                    style={{ fontSize: 10.5, color: C.text, background: C.red, border: "none", borderRadius: 5, padding: "3px 8px", cursor: "pointer" }}
                                  >
                                    Yes
                                  </button>
                                  <button
                                    onClick={() => setDeleteConfirmId(null)}
                                    title="Cancel"
                                    style={{ fontSize: 10.5, color: C.muted, background: "none", border: `1px solid ${C.border}`, borderRadius: 5, padding: "3px 7px", cursor: "pointer" }}
                                  >
                                    No
                                  </button>
                                </>
                              ) : (
                                <button
                                  onClick={() => setDeleteConfirmId(t.id)}
                                  title="Delete template"
                                  style={{ fontSize: 11, color: C.red, background: "none", border: `1px solid ${C.border}`, borderRadius: 5, padding: "3px 7px", cursor: "pointer" }}
                                >
                                  🗑️
                                </button>
                              )}
                            </div>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </>
              )}
              {/* Draft portfolios */}
              {builderTab === "drafts" &&
                (drafts.length === 0 ? (
                  <div style={{ fontSize: 11.5, color: C.faint, padding: "8px 0", lineHeight: 1.5 }}>
                    No drafts yet. Build a strategy and press <b>Add to Drafts</b> to park it here for later.
                  </div>
                ) : (
                  <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                    {drafts.map((d) => (
                      <div key={d.id} style={{ background: C.surface2, border: `1px solid ${C.border}`, borderRadius: 8, padding: "8px 10px" }}>
                        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                          <div style={{ minWidth: 0 }}>
                            <div style={{ fontSize: 11.5, fontWeight: 700 }}>{d.name}</div>
                            <div style={{ fontSize: 10, color: C.faint }}>
                              {d.symbol} · {d.expiry} · {d.legs.length} leg{d.legs.length === 1 ? "" : "s"}
                            </div>
                          </div>
                          <div style={{ display: "flex", gap: 6, flexShrink: 0 }}>
                            <button
                              onClick={() => loadDraft(d)}
                              style={{ fontSize: 10.5, color: C.gold, background: "none", border: `1px solid ${C.border}`, borderRadius: 5, padding: "3px 9px", cursor: "pointer" }}
                            >
                              Load
                            </button>
                            <button
                              onClick={() => deleteDraft(d.id)}
                              title="Delete draft"
                              style={{ fontSize: 11, color: C.red, background: "none", border: `1px solid ${C.border}`, borderRadius: 5, padding: "3px 8px", cursor: "pointer" }}
                            >
                              🗑️
                            </button>
                          </div>
                        </div>
                      </div>
                    ))}
                  </div>
                ))}

              {/* Issue #160: Scheduled / AMO view. A queued paper AMO is a
                  StrikeNova record, never an exchange order; only QUEUED rows
                  may be cancelled, and a cancelled AMO never fills. */}
              {builderTab === "amo" && (
                <div>
                  <div style={{ display: "flex", alignItems: "flex-start", gap: 8, flexWrap: "wrap", marginBottom: 10 }}>
                    <div style={{ fontSize: 10.5, color: C.muted, lineHeight: 1.55, flex: 1, minWidth: 200 }}>
                      Paper AMOs queued in StrikeNova for the next verified session. They are never sent to Upstox or any exchange. No position, cash or journal change exists until a simulated fill; unfilled AMOs expire at that session&apos;s close. Simulated fills are priced from the chain&apos;s last-traded price (LTP), not a bid/ask quote — never a guaranteed executable price.
                    </div>
                    <button
                      onClick={() => {
                        // An explicit refresh retires the previous cancel
                        // failure banner; it describes a state the reload
                        // below just superseded.
                        setAmoCancelError(null);
                        loadAmoOrders();
                      }}
                      style={{ fontSize: 10.5, color: C.text, background: "none", border: `1px solid ${C.border}`, borderRadius: 5, padding: "3px 9px", cursor: "pointer", flexShrink: 0 }}
                    >
                      Refresh
                    </button>
                  </div>
                  {amoError && (
                    <div style={{ fontSize: 11, color: C.red, marginBottom: 8, lineHeight: 1.5 }}>{amoError}</div>
                  )}
                  {amoCancelError && (
                    <div style={{ fontSize: 11, color: C.red, marginBottom: 8, lineHeight: 1.5 }}>{amoCancelError}</div>
                  )}
                  {/* Queue/cancel confirmations land here too, where the user
                      acts on the queue. The ticket column hides its copy of
                      this notice while this tab is open, so it is never
                      rendered twice. */}
                  {amoNotice && (
                    <div style={{ fontSize: 11, color: C.gold, border: "1px solid rgba(201,161,90,0.45)", borderRadius: 8, padding: "6px 10px", marginBottom: 8, lineHeight: 1.5 }}>{amoNotice}</div>
                  )}
                  {!amoError && amoOrders.length === 0 && (
                    <div style={{ fontSize: 11.5, color: C.faint, padding: "8px 0", lineHeight: 1.5 }}>
                      No scheduled AMOs. Choose <b>AMO · next session</b> timing in the ticket above to queue one.
                    </div>
                  )}
                  <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                    {amoOrders.map((o) => (
                      <AmoOrderCard
                        key={o.amo_id}
                        order={o}
                        cancelling={amoCancelInFlight === o.amo_id}
                        cancelDisabled={Boolean(amoCancelInFlight)}
                        onCancel={() => cancelAmo(o.amo_id)}
                      />
                    ))}
                  </div>
                </div>
              )}
            </div>
          </aside>

          <section style={columnScroll}>
            {/* Strategy identity strip */}
            <div
              style={{
                display: "flex",
                alignItems: "center",
                gap: 10,
                flexWrap: "wrap",
                background: C.surface,
                border: `1px solid ${C.border}`,
                borderRadius: 10,
                padding: "10px 14px",
              }}
            >
              <span style={{ fontSize: 9.5, letterSpacing: 1, color: C.faint, fontWeight: 700 }}>STRATEGY</span>
              {legs.length > 0 ? (
                <>
                  <input
                    value={strategyName ?? ""}
                    onChange={(e) => {
                      setStrategyName(e.target.value.trim() || null);
                      markStrategyEdited();
                    }}
                    placeholder="Strategy name"
                    title="Strategy name"
                    style={{
                      background: C.surface2,
                      color: C.text,
                      border: `1px solid ${C.border}`,
                      borderRadius: 6,
                      padding: "4px 8px",
                      fontSize: 12.5,
                      fontWeight: 700,
                      width: 170,
                      maxWidth: "100%",
                    }}
                  />
                  <span
                    style={{
                      padding: "2px 9px",
                      borderRadius: 999,
                      fontSize: 9.5,
                      fontWeight: 700,
                      letterSpacing: 0.6,
                      color: strategySource === "template" ? C.gold : strategySource === "modified" ? C.text : C.muted,
                      background: strategySource === "template" ? "rgba(201,161,90,0.12)" : strategySource === "modified" ? "rgba(231,233,238,0.08)" : "rgba(136,146,166,0.1)",
                      border: `1px solid ${strategySource === "template" ? "rgba(201,161,90,0.35)" : C.border}`,
                    }}
                  >
                    {strategySourceLabel(strategySource)}
                  </span>
                  <span
                    style={{
                      padding: "2px 9px",
                      borderRadius: 999,
                      fontSize: 9.5,
                      fontWeight: 700,
                      letterSpacing: 0.6,
                      color: reviewOpen ? C.gold : C.faint,
                      background: reviewOpen ? "rgba(201,161,90,0.1)" : "rgba(136,146,166,0.08)",
                      border: `1px solid ${reviewOpen ? "rgba(201,161,90,0.35)" : C.border}`,
                    }}
                  >
                    {reviewOpen ? "UNDER REVIEW" : "DRAFT"}
                  </span>
                  <span style={{ fontSize: 11.5, color: C.muted }}>
                    {symbol} · {fmtExpiry(expiry)} · {legs.length} leg{legs.length === 1 ? "" : "s"}
                  </span>
                  <span style={{ fontSize: 11.5, color: C.muted }}>
                    Capital / Premium Requirement:{" "}
                    <span style={{ color: C.text, fontWeight: 700 }}>₹{fmtIN(calc.premiumOutlay, 2)}</span>
                  </span>
                </>
              ) : (
                <span style={{ fontSize: 11.5, color: C.faint }}>No strategy yet — build legs to see the summary.</span>
              )}
            </div>

            {/* Phase 6.8E: Dynamic template resolution panel */}
            {dynamicTemplateId && (
              <div style={{ background: C.surface2, border: `1px solid ${C.border}`, borderRadius: 8, padding: "8px 12px" }}>
                <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 6 }}>
                  <span style={{ fontSize: 10, fontWeight: 700, color: C.gold, letterSpacing: 0.5 }}>DYNAMIC FORMULA</span>
                  <button
                    onClick={() => reEvaluateDynamicTemplate(dynamicTemplateId)}
                    disabled={dynamicResolutionLoading}
                    style={{
                      fontSize: 10, fontWeight: 700,
                      color: dynamicResolutionLoading ? C.faint : C.gold,
                      background: dynamicResolutionLoading ? "transparent" : "rgba(201,161,90,0.1)",
                      border: `1px solid ${dynamicResolutionLoading ? C.border : C.gold}`,
                      borderRadius: 4, padding: "2px 8px",
                      cursor: dynamicResolutionLoading ? "not-allowed" : "pointer",
                    }}
                  >
                    {dynamicResolutionLoading ? "Resolving..." : "\u21bb Re-evaluate"}
                  </button>
                  {dynamicResolution?.status && (
                    <span style={{ fontSize: 9, color: C.muted }}>
                      {dynamicResolution.status === "RESOLVED" ? "\u2713 Live prices" : dynamicResolution.status}
                    </span>
                  )}
                </div>
                {dynamicResolutionError && (
                  <div style={{ fontSize: 10, color: C.red, marginBottom: 4 }}>{dynamicResolutionError}</div>
                )}
                {dynamicResolution?.legs?.length > 0 && (
                  <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                    {dynamicResolution.legs.map((rl, i) => {
                      const formulaLeg = legs[i];
                      const sm = formulaLeg?.strikeMode || "fixed";
                      const em = formulaLeg?.expiryMode || "fixed";
                      const isFormula = sm !== "fixed" || em !== "fixed";
                      if (!isFormula) return null;
                      return (
                        <div key={i} style={{ fontSize: 10, color: C.muted, display: "flex", gap: 8, alignItems: "center" }}>
                          <span style={{ color: C.text, fontWeight: 600, minWidth: 60 }}>
                            {formulaLeg.action?.toUpperCase()} {formulaLeg.type === "call" ? "CE" : "PE"} x{formulaLeg.qty}
                          </span>
                          <span>
                            {sm !== "fixed" && <span style={{ color: C.gold }}>{sm.replace(/_/g, " ").toUpperCase()}</span>}
                            {sm !== "fixed" && em !== "fixed" && <span> {"\u2192"} </span>}
                            {em !== "fixed" && <span style={{ color: C.gold }}>{em.replace(/_/g, " ").toUpperCase()}</span>}
                          </span>
                          <span style={{ color: C.text, fontWeight: 600 }}>
                            {"\u2192"} {rl.resolved_strike} {"\u00b7"} {rl.resolved_expiry}
                          </span>
                          {rl.current_price != null && (
                            <span style={{ color: C.muted }}>{"\u20b9"}{rl.current_price}</span>
                          )}
                          {rl.price_status === "stale" && (
                            <span style={{ fontSize: 9, color: C.red }}>stale</span>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
                {dynamicResolution?.warnings?.length > 0 && (
                  <div style={{ fontSize: 10, color: C.gold, marginTop: 4 }}>
                    {dynamicResolution.warnings.join(" \u00b7 ")}
                  </div>
                )}
              </div>
            )}

            {/* Phase 6.9: Execution change confirmation dialog */}
            {executeConfirmOpen && executePreviewResult && (
              <div style={{ background: C.surface2, border: `1px solid ${C.gold}`, borderRadius: 8, padding: "10px 12px" }}>
                <div style={{ fontSize: 11, fontWeight: 700, color: C.gold, marginBottom: 6 }}>⚠ EXECUTION CHANGED SINCE PREVIEW</div>
                {executePreviewResult.changes.map((c, i) => (
                  <div key={i} style={{ fontSize: 10.5, color: C.text, marginBottom: 4 }}>
                    <span style={{ fontWeight: 600 }}>Leg {c.position + 1} {c.field}:</span>{" "}
                    <span style={{ color: C.muted, textDecoration: "line-through" }}>{String(c.preview_value)}</span>
                    {' → '}<span style={{ color: C.gold, fontWeight: 600 }}>{String(c.fresh_value)}</span>
                  </div>
                ))}
                <div style={{ display: "flex", gap: 6, marginTop: 8 }}>
                  <button
                    onClick={() => {
                      // Send ALL legs' resolved values as confirmation baseline
                      const confirmed = buildPreviewConfirmation(executePreviewResult.legs);
                      doExecuteV2(executePreviewResult, confirmed);
                    }}
                    disabled={executeConfirmLoading}
                    style={{ fontSize: 10.5, fontWeight: 700, color: "#0B0E14", background: C.gold, border: "none", borderRadius: 6, padding: "5px 12px", cursor: executeConfirmLoading ? "not-allowed" : "pointer" }}
                  >
                    {executeConfirmLoading ? "Executing…" : "Confirm & Execute"}
                  </button>
                  <button
                    onClick={() => { setExecuteConfirmOpen(false); setExecutePreviewResult(null); }}
                    disabled={executeConfirmLoading}
                    style={{ fontSize: 10.5, fontWeight: 700, color: C.muted, background: C.surface, border: `1px solid ${C.border}`, borderRadius: 6, padding: "5px 12px", cursor: "pointer" }}
                  >
                    Cancel
                  </button>
                </div>
              </div>
            )}

            {/* Phase 6.10: Retry failed V2 execution */}
            {lastFailedExecution && !executeConfirmOpen && (
              <div style={{ background: C.surface2, border: `1px solid ${C.red}`, borderRadius: 8, padding: "10px 12px", marginTop: 6 }}>
                <div style={{ fontSize: 11, fontWeight: 700, color: C.red, marginBottom: 6 }}>✕ EXECUTION FAILED</div>
                <div style={{ fontSize: 10, color: C.muted, marginBottom: 8 }}>
                  The execution could not be completed. You can retry with the same order identity.
                </div>
                <div style={{ display: "flex", gap: 6 }}>
                  <button
                    onClick={retryExecuteV2}
                    style={{ fontSize: 10.5, fontWeight: 700, color: "#0B0E14", background: C.gold, border: "none", borderRadius: 6, padding: "5px 12px", cursor: "pointer" }}
                  >
                    Retry
                  </button>
                  <button
                    onClick={() => { setLastFailedExecution(null); }}
                    style={{ fontSize: 10.5, fontWeight: 700, color: C.muted, background: C.surface, border: `1px solid ${C.border}`, borderRadius: 6, padding: "5px 12px", cursor: "pointer" }}
                  >
                    Dismiss
                  </button>
                </div>
              </div>
            )}

{calc.calculationWarnings.length > 0 && (
              <div
                style={{
                  background: "rgba(224,163,58,0.08)",
                  border: "1px solid rgba(224,163,58,0.35)",
                  borderRadius: 8,
                  padding: "8px 12px",
                  fontSize: 11,
                  color: C.gold,
                  lineHeight: 1.5,
                }}
              >
                {calc.calculationWarnings.join(" ")}
              </div>
            )}

            {/* Header row: risk / reward summary blocks */}
            <div style={{ display: "grid", gridTemplateColumns: isMobile ? "repeat(2, 1fr)" : "repeat(6, 1fr)", gap: 10 }}>
              <SummaryBlock
                label={netTotal > 0 ? "Net Debit" : netTotal < 0 ? "Net Credit" : "Net Premium"}
                value={!legs.length ? "—" : `₹${fmtIN(Math.abs(netTotal), 2)}`}
                sub={!legs.length ? "" : netTotal > 0 ? "debit paid" : netTotal < 0 ? "credit received" : "zero premium flow"}
                color={!legs.length ? C.text : netTotal > 0 ? C.gold : netTotal < 0 ? C.green : C.text}
              />
              <SummaryBlock
                label="Max Profit"
                value={!legs.length ? "—" : maxProfitUnlimited ? "Unlimited" : `+₹${fmtIN(maxProfit, 2)}`}
                sub="at expiry"
                color={C.green}
              />
              <SummaryBlock
                label="Max Loss"
                value={!legs.length ? "—" : maxLossUnlimited ? "Unlimited" : `−₹${fmtIN(Math.abs(maxLoss), 2)}`}
                sub="at expiry"
                color={C.red}
              />
              <SummaryBlock
                label={breakevens.length > 1 ? "Breakevens" : "Breakeven"}
                value={!legs.length ? "—" : breakevens.length ? breakevens.map((b) => fmtIN(b)).join(" · ") : "—"}
                sub="P&L = 0 at expiry"
                color={C.gold}
              />
              <SummaryBlock
                label="Reward / Risk"
                value={
                  !legs.length
                    ? "—"
                    : rewardRiskUnlimited
                      ? maxProfitUnlimited
                        ? "Unlimited"
                        : "N/A"
                      : rewardRisk != null
                        ? rewardRisk.toFixed(2)
                        : "—"
                }
                sub="max profit ÷ max loss"
                color={rewardRiskUnlimited ? C.gold : rewardRisk != null && rewardRisk >= 1 ? C.green : C.text}
              />
              <SummaryBlock
                label="Premium ROI"
                value={
                  !legs.length ? "—" : roiUnlimited ? "Unlimited" : roi != null ? `${roi >= 0 ? "+" : ""}${roi.toFixed(1)}%` : "N/A"
                }
                sub="return on premium outlay"
                color={roiUnlimited ? C.gold : roi != null && roi >= 0 ? C.green : roi != null ? C.red : C.text}
              />
            </div>

            {/* Feature navigation + interactive workspace */}
            <div style={panel}>
              <div style={{ display: "flex", gap: 6, marginBottom: 12, flexWrap: "wrap", borderBottom: `1px solid ${C.border}`, paddingBottom: 10 }}>
                {[
                  ["iv", "IV"],
                  ["analytics", "Analytics"],
                  ["graph", "Payoff Graph"],
                  ["table", "P&L Table"],
                  ["greeks", "Greeks"],
                  ["strategyChart", "Strategy Chart"],
                  ["scenario", "Scenario"],
                ].map(([key, label]) => (
                  <button key={key} onClick={() => setPayoffTab(key)} style={tabBtn(payoffTab === key)}>
                    {label}
                  </button>
                ))}
              </div>

              {payoffTab === "analytics" ? (
                <AnalyticsPanel chainCache={chainCache} spot={spot} expiry={expiry} symbol={symbol} isMobile={isMobile} />
              ) : payoffTab === "iv" ? (
                <IVAnalyticsPanel chainCache={chainCache} spot={spot} expiry={expiry} isMobile={isMobile} />
              ) : legs.length === 0 ? (
                <div style={{ fontSize: 12, color: C.faint, padding: "40px 0", textAlign: "center" }}>
                  Add legs to see the payoff graph, P&amp;L table, Greeks, strategy chart and scenario analysis here (the IV tab works from the loaded chain alone).
                </div>
              ) : payoffTab === "graph" ? (
                <>
                  <div style={{ height: isMobile ? 260 : 360 }}>
                    <ResponsiveContainer width="100%" height="100%">
                      <ComposedChart data={payoffData}>
                        <CartesianGrid stroke={C.border} strokeDasharray="3 3" />
                        <XAxis dataKey="strike" stroke={C.faint} fontSize={10.5} tickFormatter={(v) => fmtIN(v)} />
                        <YAxis yAxisId="pnl" stroke={C.faint} fontSize={10.5} tickFormatter={(v) => `₹${fmtIN(v, 2)}`} />
                        <YAxis yAxisId="oi" orientation="right" stroke={C.faint} fontSize={10.5} tickFormatter={(v) => fmtIN(v)} />
                        <ReferenceLine yAxisId="pnl" y={0} stroke={C.faint} />
                        {spot != null && (
                          <ReferenceLine yAxisId="pnl" x={strikesSorted.reduce((a, b) => (Math.abs(b - spot) < Math.abs(a - spot) ? b : a))} stroke={C.gold} strokeDasharray="4 2" />
                        )}
                        <Tooltip contentStyle={{ background: C.surface2, border: `1px solid ${C.border}`, borderRadius: 8, fontSize: 11.5 }} />
                        <Bar yAxisId="oi" dataKey="callOI" fill="rgba(225,82,82,0.5)" name="Call OI" />
                        <Bar yAxisId="oi" dataKey="putOI" fill="rgba(76,175,125,0.5)" name="Put OI" />
                        <Line yAxisId="pnl" type="monotone" dataKey="pnl" stroke={C.gold} strokeWidth={2} dot={false} name="P&L" />
                      </ComposedChart>
                    </ResponsiveContainer>
                  </div>

                  {/* Bottom controls: target slider + date-to-expiry timeline */}
                  <div style={{ marginTop: 12, background: C.surface2, border: `1px solid ${C.border}`, borderRadius: 8, padding: "10px 12px" }}>
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 8, flexWrap: "wrap", gap: 6 }}>
                      <span style={{ fontSize: 11.5, color: C.muted }}>
                        <span style={{ color: C.text, fontWeight: 700 }}>{symbol}</span> Target:{" "}
                        <span style={{ color: C.gold, fontWeight: 700 }}>{targetPrice != null ? fmtIN(targetPrice, 2) : "—"}</span>
                        <span style={{ color: targetPct >= 0 ? C.green : C.red, fontWeight: 700 }}>
                          {" "}({targetPct >= 0 ? "+" : ""}
                          {targetPct}%)
                        </span>
                      </span>
                      <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                        <StepButton onClick={() => setTargetPct((v) => Math.max(-15, +(v - 0.5).toFixed(1)))}>−</StepButton>
                        <span style={{ fontSize: 10.5, color: C.muted }}>0.5%</span>
                        <StepButton onClick={() => setTargetPct((v) => Math.min(15, +(v + 0.5).toFixed(1)))}>+</StepButton>
                      </div>
                    </div>
                    <input
                      type="range"
                      min={-15}
                      max={15}
                      step={0.5}
                      value={targetPct}
                      onChange={(e) => setTargetPct(Number(e.target.value))}
                      style={{ width: "100%" }}
                    />
                    {targetPnl != null && (
                      <div style={{ fontSize: 12, marginTop: 6 }}>
                        Projected {targetPnl >= 0 ? "profit" : "loss"}:{" "}
                        <span style={{ color: targetPnl >= 0 ? C.green : C.red, fontWeight: 700 }}>₹{fmtIN(Math.abs(targetPnl), 2)}</span>
                      </div>
                    )}
                    {daysToExpiry != null && (
                      <div style={{ marginTop: 10 }}>
                        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 6 }}>
                          <span style={{ fontSize: 11, color: C.muted }}>
                            Date to expiry: <span style={{ color: C.gold, fontWeight: 700 }}>{fmtExpiry(expiry)}</span>
                          </span>
                          <span style={{ fontSize: 11, fontWeight: 700, color: daysToExpiry <= 3 ? C.red : C.muted }}>
                            {daysToExpiry === 0 ? "EXPIRY DAY" : `D-${daysToExpiry}`}
                          </span>
                        </div>
                        <div style={{ position: "relative", height: 6, borderRadius: 3, background: "#0B0E14", overflow: "hidden" }}>
                          <div
                            style={{
                              position: "absolute",
                              top: 0,
                              bottom: 0,
                              left: 0,
                              width: `${expiryFillPct}%`,
                              background: "linear-gradient(90deg, rgba(201,161,90,0.45), #C9A15A)",
                              borderRadius: 3,
                            }}
                          />
                        </div>
                        <div style={{ display: "flex", justifyContent: "space-between", marginTop: 4, fontSize: 9.5, color: C.faint }}>
                          <span>NOW</span>
                          <span>payoff shown at expiry</span>
                        </div>
                      </div>
                    )}
                  </div>

                  <div style={{ fontSize: 10, color: C.faint, marginTop: 8 }}>
                    Bars show live open interest (red = Call OI, green = Put OI) at each strike, at expiry payoff.
                  </div>
                </>
              ) : payoffTab === "table" ? (
                <div style={{ overflowY: "auto", maxHeight: 420 }}>
                  <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 11.5 }}>
                    <thead>
                      <tr style={{ color: C.muted, fontSize: 10 }}>
                        <th style={{ padding: 6, textAlign: "left" }}>Underlying at expiry</th>
                        <th style={{ padding: 6 }}>P&L</th>
                      </tr>
                    </thead>
                    <tbody>
                      {payoffData.map((d) => (
                        <tr key={d.strike} className="paper-row" style={{ borderTop: `1px solid ${C.border}` }}>
                          <td style={{ padding: 6 }}>{fmtIN(d.strike)}</td>
                          <td style={{ padding: 6, color: d.pnl >= 0 ? C.green : C.red }}>₹{fmtIN(d.pnl, 2)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : payoffTab === "greeks" ? (
                greekAnalytics ? (
                  <GreekAnalyticsPanel analytics={greekAnalytics} isMobile={isMobile} />
                ) : (
                  <div style={{ fontSize: 12, color: C.faint, padding: "40px 0", textAlign: "center" }}>
                    Add legs to see live vs modelled Greek analytics.
                  </div>
                )
              ) : payoffTab === "scenario" ? (
                <ScenarioPanel
                  result={scenarioResult}
                  matrix={scenarioMatrix}
                  axis={scenGridAxis}
                  onAxisChange={setScenGridAxis}
                  spotPct={scenSpotPct}
                  onSpotPct={setScenSpotPct}
                  ivShift={scenIvShift}
                  onIvShift={setScenIvShift}
                  timeDays={scenTimeDays}
                  onTimeDays={setScenTimeDays}
                  rate={scenRate}
                  onRate={setScenRate}
                  div={scenDiv}
                  onDiv={setScenDiv}
                  onReset={resetScenario}
                  isMobile={isMobile}
                />
              ) : (
                /* Strategy Chart: one payoff line per leg + combined */
                <div>
                  <div style={{ display: "flex", flexDirection: "column", gap: 4, marginBottom: 10 }}>
                    <div style={{ fontSize: 12, color: C.text, fontWeight: 700 }}>Leg-by-leg payoff at expiry</div>
                    <div style={{ fontSize: 10.5, color: C.muted }}>Each line is one leg's P&amp;L vs the underlying; the gold line is the combined position.</div>
                  </div>
                  <div style={{ height: isMobile ? 260 : 340 }}>
                    <ResponsiveContainer width="100%" height="100%">
                      <ComposedChart data={legPayoffData}>
                        <CartesianGrid stroke={C.border} strokeDasharray="3 3" />
                        <XAxis dataKey="strike" stroke={C.faint} fontSize={10.5} tickFormatter={(v) => fmtIN(v)} />
                        <YAxis stroke={C.faint} fontSize={10.5} tickFormatter={(v) => `₹${fmtIN(v, 2)}`} />
                        <ReferenceLine y={0} stroke={C.faint} />
                        <Tooltip contentStyle={{ background: C.surface2, border: `1px solid ${C.border}`, borderRadius: 8, fontSize: 11.5 }} />
                        {legs.map((l, i) => (
                          <Line
                            key={l.id}
                            type="monotone"
                            dataKey={`leg${i}`}
                            stroke={LEG_COLORS[i % LEG_COLORS.length]}
                            strokeWidth={1.5}
                            dot={false}
                            name={`${l.action.toUpperCase()} ${fmtIN(l.strike)} ${l.type === "call" ? "CE" : "PE"}`}
                          />
                        ))}
                        <Line type="monotone" dataKey="combined" stroke={C.gold} strokeWidth={2.5} dot={false} name="Combined" />
                      </ComposedChart>
                    </ResponsiveContainer>
                  </div>
                  <div style={{ display: "flex", gap: 10, flexWrap: "wrap", marginTop: 10 }}>
                    {legs.map((l, i) => (
                      <span key={l.id} style={{ display: "inline-flex", alignItems: "center", gap: 5, fontSize: 10.5, color: C.muted }}>
                        <span style={{ width: 10, height: 3, borderRadius: 2, background: LEG_COLORS[i % LEG_COLORS.length] }} />
                        {l.action.toUpperCase()} {fmtIN(l.strike)} {l.type === "call" ? "CE" : "PE"}×{l.qty * multiplier}
                      </span>
                    ))}
                    <span style={{ display: "inline-flex", alignItems: "center", gap: 5, fontSize: 10.5, color: C.muted }}>
                      <span style={{ width: 10, height: 3, borderRadius: 2, background: C.gold }} />
                      Combined
                    </span>
                  </div>
                </div>
              )}
            </div>

            {/* Account growth (equity curve) */}
            <div style={panel}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 12, flexWrap: "wrap", gap: 8 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                  <div style={{ fontSize: fluid(12, 14), fontWeight: 800, letterSpacing: 0.8, color: C.text }}>📈 ACCOUNT GROWTH (EQUITY CURVE)</div>
                  {eqDelta != null && (
                    <span
                      style={{
                        fontSize: 10.5,
                        fontWeight: 700,
                        color: eqDelta >= 0 ? C.green : C.red,
                        background: eqDelta >= 0 ? "rgba(76,175,125,0.1)" : "rgba(225,82,82,0.1)",
                        border: `1px solid ${eqDelta >= 0 ? "rgba(76,175,125,0.35)" : "rgba(225,82,82,0.35)"}`,
                        borderRadius: 999,
                        padding: "2px 9px",
                      }}
                    >
                      {eqDelta >= 0 ? "▲" : "▼"} {fmtIN(Math.abs(eqDelta), 2)} vs start
                    </span>
                  )}
                </div>
                {equityHistory.length > 1 && (
                  <div style={{ fontSize: 11, color: C.faint }}>
                    Last: <span style={{ color: eqColor, fontWeight: 700 }}>₹{fmtIN(eqLast, 2)}</span>
                  </div>
                )}
              </div>
              {equityHistory.length <= 1 ? (
                <div style={{ display: "flex", alignItems: "center", justifyContent: "center", height: 220, fontSize: 12, color: C.faint, textAlign: "center", padding: "0 20px" }}>
                  The equity curve builds while you trade during market hours (09:15–15:30 IST). Trade a few paper positions and it will draw here.
                </div>
              ) : (
                <div style={{ height: 220 }}>
                  <ResponsiveContainer width="100%" height="100%">
                    <LineChart data={equityHistory}>
                      <CartesianGrid stroke={C.border} strokeDasharray="3 3" />
                      <XAxis
                        dataKey="time"
                        stroke={C.faint}
                        fontSize={10.5}
                        tickFormatter={(t) => new Date(t).toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" })}
                      />
                      <YAxis stroke={C.faint} fontSize={10.5} domain={["auto", "auto"]} tickFormatter={(v) => `₹${fmtIN(v, 2)}`} width={80} />
                      <ReferenceLine y={paperStartingCapital} stroke={C.faint} strokeDasharray="4 2" />
                      <Tooltip
                        contentStyle={{ background: C.surface2, border: `1px solid ${C.border}`, borderRadius: 8, fontSize: 11.5 }}
                        labelFormatter={(t) => new Date(t).toLocaleString("en-IN")}
                        formatter={(v) => [`₹${fmtIN(v, 2)}`, "Equity"]}
                      />
                      <defs>
                        <linearGradient id="eqFill" x1="0" y1="0" x2="0" y2="1">
                          <stop offset="0%" stopColor={eqColor} stopOpacity={0.3} />
                          <stop offset="100%" stopColor={eqColor} stopOpacity={0.02} />
                        </linearGradient>
                      </defs>
                      <Area type="monotone" dataKey="equity" stroke="none" fill="url(#eqFill)" />
                      <Line type="monotone" dataKey="equity" stroke={eqColor} strokeWidth={2} dot={false} name="Equity" />
                    </LineChart>
                  </ResponsiveContainer>
                </div>
              )}
            </div>

            {/* Real-time active positions & P&L */}
            <div style={panel}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 12, flexWrap: "wrap", gap: 8 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
                  <div style={{ fontSize: fluid(12, 14), fontWeight: 800, letterSpacing: 0.8, color: C.text }}>⚡ ACTIVE POSITIONS {priceLive ? "& LIVE P&L" : "& P&L"}</div>
                  {/* Phase 5.2.1: strategy filter — built from the currently-open
                      strategy executions, never hard-coded. */}
                  {strategyFilters.length > 0 && (
                    <select
                      value={strategyFilter ?? ""}
                      onChange={(e) => setStrategyFilter(e.target.value || null)}
                      title="Filter active positions by strategy (options are the currently-open strategy executions)"
                      style={{ fontSize: 10.5, background: C.surface2, color: C.text, border: `1px solid ${C.border}`, borderRadius: 6, padding: "3px 8px", maxWidth: 230 }}
                    >
                      <option value="">ALL OPEN POSITIONS ({positionsWithLtp.length})</option>
                      {strategyFilters.map((o) => (
                        <option key={o.executionId} value={o.executionId}>
                          {o.strategyName.toUpperCase()} ({o.count})
                        </option>
                      ))}
                    </select>
                  )}
                  {positionsWithLtp.length > 0 && (
                    <Badge variant={totalUnrealized >= 0 ? "positive" : "negative"}>
                      {totalUnrealized >= 0 ? "+" : "−"}₹{fmtIN(Math.abs(totalUnrealized), 2)} unrealized
                    </Badge>
                  )}
                </div>
                <div style={{ display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
                  <div style={{ fontSize: 10.5, color: C.faint }}>
                    {priceLive
                    ? "mark-to-market at live prices · simplified simulator (no margin/brokerage/taxes)"
                    : "mark-to-market at last available (closing) prices · market closed · simplified simulator"}
                  </div>
                  <ActionButton
                    variant="destructive"
                    size="sm"
                    onClick={openExitAll}
                    disabled={positionsWithLtp.length === 0 || orderInFlight || bulkBusy}
                    title={positionsWithLtp.length === 0 ? "No open positions" : marketNotOpen ? MARKET_CLOSED_MSG : "Close ALL open paper positions at the current market price"}
                  >
                    {bulkBusy ? "EXITING…" : positionsWithLtp.length === 0 ? "EXIT ALL · No open positions" : "EXIT ALL"}
                  </ActionButton>
                </div>
              </div>

              {/* Phase 5.2: bulk-exit result banner (mirrors the server result) */}
              <BulkExitResultBanner result={bulkResult} onDismiss={() => setBulkResult(null)} />

              {/* Phase 5.2.1 strategy-grouped cards: one card per open strategy
                  execution (or the selected one). EXIT STRATEGY closes exactly
                  that execution; EXIT ALL (above) closes the whole account. */}
              {visibleGroups.some((g) => g.isStrategy) && (
                <div style={{ display: "flex", flexWrap: "wrap", gap: 8, marginBottom: 10 }}>
                  {visibleGroups.map((g) => (
                    <div
                      key={g.executionId ?? "standalone"}
                      style={{ display: "flex", alignItems: "center", gap: 8, background: C.surface2, border: `1px solid ${C.border}`, borderRadius: 8, padding: "5px 8px 5px 10px" }}
                    >
                      <div style={{ fontSize: 10.5, color: C.muted, lineHeight: 1.4 }}>
                        <span style={{ fontWeight: 800, color: C.text, letterSpacing: 0.3 }}>{g.strategyName.toUpperCase()}</span>
                        {" · "}{g.positions.length} leg{g.positions.length === 1 ? "" : "s"}
                        {" · ≈₹"}{g.value == null ? "—" : fmtIN(g.value, 2)}
                        {" · "}
                        <span style={{ color: g.unrealized == null ? C.muted : g.unrealized >= 0 ? C.green : C.red }}>
                          {g.unrealized == null ? "P&L —" : `${g.unrealized >= 0 ? "+" : "−"}₹${fmtIN(Math.abs(g.unrealized), 2)}`}
                        </span>
                      </div>
                      {g.isStrategy && (
                        <button
                          onClick={() => openExitStrategy(g)}
                          disabled={orderInFlight || bulkBusy}
                          title={marketNotOpen ? MARKET_CLOSED_MSG : "Exit every open position of this strategy at the current market price"}
                          style={{ fontSize: 10.5, fontWeight: 700, color: C.gold, background: "none", border: `1px solid rgba(201,161,90,0.5)`, borderRadius: 6, padding: "3px 9px", cursor: orderInFlight || bulkBusy ? "default" : marketNotOpen ? "not-allowed" : "pointer", opacity: orderInFlight || bulkBusy || marketNotOpen ? 0.5 : 1 }}
                        >
                          EXIT STRATEGY
                        </button>
                      )}
                    </div>
                  ))}
                </div>
              )}
              {portfolioError && (
                <div style={{ fontSize: 11.5, color: C.gold, marginBottom: 8, lineHeight: 1.5 }}>
                  ⚠️ Could not load the server portfolio: {portfolioError} — positions and cash below are not authoritative.
                </div>
              )}
              {visiblePositions.length === 0 ? (
                <div style={{ fontSize: 12.5, color: C.faint, padding: "18px 0" }}>
                  {portfolioError ? "No position data loaded from the server." : "No open positions."}
                </div>
              ) : (
                <Table
                  compact
                  columns={[
                    {
                      key: "ticker",
                      header: "Ticker",
                      render: (_, row) => (
                        <div>
                          <span style={{ color: row.action === "buy" ? C.green : C.red, fontWeight: 700 }}>{row.action.toUpperCase()}</span> {row.symbol} {fmtIN(row.strike)} {row.type === "call" ? "CE" : "PE"}
                          <div style={{ fontSize: 10, color: C.faint }}>{row.expiry}</div>
                        </div>
                      ),
                    },
                    { key: "strategy", header: "Strategy", render: (v) => v ?? "Custom" },
                    { key: "qty", header: "Qty", align: "right" },
                    { key: "entry", header: "Entry Price", align: "right", render: (_, row) => formatOptionPrice(row.entryPremium) },
                    { key: "ltp", header: priceLive ? "Current LTP" : "Last Price", align: "right", render: (_, row) => formatOptionPrice(row.currentLtp) },
                    {
                      key: "pnl",
                      header: priceLive ? "Live P&L" : "P&L (last)",
                      align: "right",
                      render: (_, row) => (
                        <span style={{ color: row.unrealizedPnl == null ? C.muted : row.unrealizedPnl >= 0 ? C.green : C.red }}>
                          {row.unrealizedPnl == null ? "-" : `${row.unrealizedPnl >= 0 ? "+" : ""}₹${fmtIN(row.unrealizedPnl, 2)}`}
                        </span>
                      ),
                    },
                    {
                      key: "exit",
                      header: "Exit",
                      align: "right",
                      render: (_, row) => (
                        <div style={{ display: "flex", gap: 4, alignItems: "center", justifyContent: "flex-end" }}>
                          <input
                            type="number"
                            min={1}
                            max={row.qty}
                            value={exitQtyMap[row.positionId] ?? row.qty}
                            onChange={(e) =>
                              setExitQtyMap((prev) => ({ ...prev, [row.positionId]: Math.max(1, Number(e.target.value) || 1) }))
                            }
                            disabled={orderInFlight}
                            title="Exit quantity in lots (partial exits supported)"
                            style={{ width: 46, fontSize: 11, textAlign: "center", background: C.surface2, color: C.text, border: `1px solid ${C.border}`, borderRadius: 6, padding: "4px 6px" }}
                          />
                          <ActionButton
                            variant="secondary"
                            size="sm"
                            onClick={() => closePosition(row.positionId ?? row.id)}
                            disabled={orderInFlight || marketNotOpen}
                            title={orderInFlight ? "Processing…" : marketNotOpen ? MARKET_CLOSED_MSG : "Exit this many lots at the current market price"}
                          >
                            Exit
                          </ActionButton>
                        </div>
                      ),
                    },
                  ]}
                  data={visiblePositions.map((p) => ({ ...p, strategy: p.strategyName, qty: p.qty, entry: p.entryPremium, ltp: p.currentLtp, pnl: p.unrealizedPnl }))}
                  keyExtractor={(row) => row.id}
                />
              )}
            </div>
          </section>
        </div>
      )}

      {/* ================= ZONE C · TRANSACTION LOG & HISTORICAL JOURNAL ================= */}
      <JournalPanel
        journal={journal}
        journalError={journalError}
        paperHistory={paperHistory}
        journalPage={journalPage}
        onPageChange={setJournalPage}
        onExportCsv={exportHistoryCsv}
        perStrategy={perStrategy}
      />
    </div>
  );
}

/* ---------- Small presentational helpers ---------- */

/* Shared IST timestamp formatting for the AMO review and scheduled views. */

function fmtIst(iso) {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString("en-IN", {
    timeZone: "Asia/Kolkata",
    day: "2-digit",
    month: "short",
    hour: "2-digit",
    // Pinned: an explicit 24-hour cycle keeps "09:15" from rendering as
    // "9:15 am" (or "am"/"pm" at all) under a locale default that changes.
    hour12: false,
    minute: "2-digit",
  });
}

/* ---------- Review-before-execution panel (Phase 1) ---------- */

function ReviewPanel({
  strategy,
  calc,
  lotSize,
  multiplier,
  structural,
  execIssues,
  marketStatus,
  orderInFlight,
  onCancel,
  onExecute,
  // Issue #160: AMO timing. The panel is reused so the user reviews the same
  // strategy, quantities and capital figures before queuing — but an AMO is
  // LIMIT-only, is scheduled instead of executed, and can be queued while the
  // market is closed (that is the whole point).
  timing = "regular",
  amoSession = null,
  amoSessionError = null,
  amoLimitPrices = {},
  onAmoLimitChange = () => {},
  // Why the last queue attempt in this panel was refused (blocked session,
  // missing limit, API error) — the confirm button lives here, so the reason
  // must be reported here too.
  queueError = null,
}) {
  const isAmo = timing === "amo";
  const marketOpen = marketStatus?.status === "open";
  const marketClosed = marketStatus?.status === "closed";
  // An AMO is gated on calendar/session resolution, never on market hours.
  const sessionReady = Boolean(amoSession) && !amoSessionError;
  const gateOpen = isAmo ? sessionReady : marketOpen;
  const limitsPresent = amoLimitsPresent(strategy.legs, amoLimitPrices);
  const canExecute = structural.valid && !orderInFlight && (!isAmo || limitsPresent);
  // Only an AMO is gated on the session here: a regular execution re-checks
  // market hours live (`assertMarketOpen`) and the backend enforces its own
  // gate, so a closed/unverified market read must not pre-emptively lock the
  // confirm button for a regular order.
  const executeGateClosed = isAmo && !gateOpen;
  const executeDim = !canExecute || executeGateClosed;
  // One readable chain instead of a deeply nested ternary for the execute
  // button's explanation.
  let executeTitle;
  if (!structural.valid) {
    executeTitle = "Fix the strategy issues above before executing";
  } else if (isAmo && !limitsPresent) {
    executeTitle = "Enter a LIMIT price for every leg";
  } else if (orderInFlight) {
    executeTitle = isAmo ? "Queuing the paper AMO…" : "Processing order…";
  } else if (isAmo) {
    executeTitle = sessionReady
      ? "Queue this paper AMO for the next verified session (never sent to the exchange)"
      : amoSessionError || "The next verified session is still being resolved";
  } else {
    executeTitle = marketOpen
      ? "Execute as a paper trade (market re-checked at execution time)"
      : "The market reads closed / unverified — execution re-checks market hours and the backend refuses a closed-market order";
  }
  // Phase 6.2: analytical capital recomputes on every strategy change (strike,
  // action, quantity, option type, expiry, leg add/remove) — a pure client
  // recompute, no market-data polling and no broker call per edit (§17).
  const capital = useMemo(
    () => analyzeCapital(strategy.legs, { lotSize, multiplier }),
    [strategy.legs, lotSize, multiplier]
  );
  const capitalBasisLine =
    capital.value == null
      ? "ESTIMATED · UNAVAILABLE"
      : `ESTIMATED · ${(estimatedBasisLabel(capital.basis) ?? "ANALYTICAL").toUpperCase()}`;
  // Phase 6.3: return metrics for the review. The only strategy-level P&L
  // figure in the builder is the projected max profit, so these are labeled
  // AT MAX PROFIT · PROJECTED (never presented as realized P&L). Each metric
  // carries its explicit denominator and source; nothing is silently mixed,
  // fabricated or substituted (§27).
  const reviewReturns = useMemo(() => {
    const projected = calc.maxProfitUnlimited ? null : calc.maxProfit;
    return {
      returnOnCapital: calculateReturnOnCapital({
        pnl: projected,
        estimatedCapital: capital.value,
        basis: capital.basis,
        unlimited: calc.maxProfitUnlimited,
        pnlType: "PROJECTED",
        period: null,
      }),
      returnOnRiskCapital: calculateReturnOnRiskCapital({
        pnl: projected,
        maxLoss: calc.maxLoss,
        unlimited: calc.maxLossUnlimited,
        pnlType: "PROJECTED",
        period: null,
      }),
    };
  }, [calc.maxProfit, calc.maxProfitUnlimited, calc.maxLoss, calc.maxLossUnlimited, capital.value, capital.basis]);
  const fmtReviewPct = (v) => (v == null ? "N/A" : `${v >= 0 ? "+" : "−"}${Math.abs(v).toFixed(2)}%`);
  const badge = (label, color, bg, bd) => ({
    padding: "2px 9px",
    borderRadius: 999,
    fontSize: 9.5,
    fontWeight: 700,
    letterSpacing: 0.6,
    color,
    background: bg,
    border: `1px solid ${bd}`,
    whiteSpace: "nowrap",
  });
  return (
    <div style={{ marginTop: 12, border: `1px solid ${C.gold}`, borderRadius: 10, background: "rgba(201,161,90,0.06)", padding: 12 }}>
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap", marginBottom: 8 }}>
        <div style={{ fontSize: fluid(12, 13.5), fontWeight: 800, letterSpacing: 0.8, color: C.gold }}>
          {isAmo ? "REVIEW & SCHEDULE PAPER AMO" : "REVIEW PAPER TRADE"}
        </div>
        <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
          <span style={badge(strategySourceLabel(strategy.source), C.gold, "rgba(201,161,90,0.1)", "rgba(201,161,90,0.35)")}>
            {strategySourceLabel(strategy.source)}
          </span>
          <span style={badge("PAPER TRADING", C.gold, "rgba(201,161,90,0.1)", "rgba(201,161,90,0.35)")}>PAPER TRADING</span>
        </div>
      </div>

      <div style={{ fontSize: 12.5, fontWeight: 700, color: C.text, marginBottom: 8 }}>{strategy.name}</div>

      <div style={{ display: "flex", flexDirection: "column", gap: 4, marginBottom: 10 }}>
        {strategy.legs.map((l) => (
          <div key={l.id} style={{ display: "flex", justifyContent: "space-between", gap: 8, fontSize: 11.5, fontVariantNumeric: "tabular-nums" }}>
            <span>
              <span style={{ fontWeight: 700, color: l.action === "buy" ? C.green : C.red }}>
                {l.hedge ? "HEDGE · " : ""}
                {l.action.toUpperCase()}
              </span>{" "}
              {fmtIN(l.strike)} {l.type === "call" ? "CE" : "PE"} ×{l.qty * multiplier}{" "}
              <span style={{ color: C.faint }}>({l.qty * multiplier * lotSize} contracts)</span>
            </span>
            <span style={{ color: C.muted }}>@ ₹{fmtIN(l.price, 2)}</span>
          </div>
        ))}
      </div>

      {isAmo && (
        <div style={{ marginBottom: 10, border: `1px solid rgba(201,161,90,0.35)`, borderRadius: 8, padding: "8px 10px", background: "rgba(201,161,90,0.05)" }}>
          <div style={{ fontSize: 9.5, letterSpacing: 1, color: C.faint, marginBottom: 5 }}>LIMIT PRICE PER LEG · AMO IS LIMIT-ONLY · DAY</div>
          {strategy.legs.map((l) => (
            <div key={l.id} style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, fontSize: 11.5, marginBottom: 4 }}>
              <span>
                <span style={{ fontWeight: 700, color: l.action === "buy" ? C.green : C.red }}>{l.action.toUpperCase()}</span>{" "}
                {fmtIN(l.strike)} {l.type === "call" ? "CE" : "PE"} ×{l.qty * multiplier}
                <span style={{ color: C.faint }}> · chain ₹{fmtIN(l.price, 2)}</span>
              </span>
              <label style={{ display: "flex", alignItems: "center", gap: 4 }}>
                <span style={{ color: C.faint }}>Limit ₹</span>
                <input
                  type="number"
                  min={0.05}
                  step="0.05"
                  value={amoLimitPrices[l.id] ?? ""}
                  onChange={(e) => onAmoLimitChange(l.id, e.target.value)}
                  style={{ width: 88, background: C.surface2, color: C.text, border: `1px solid ${C.border}`, borderRadius: 4, padding: "2px 4px", fontSize: 11 }}
                />
              </label>
            </div>
          ))}
          <div style={{ fontSize: 9, color: C.muted, lineHeight: 1.5, marginTop: 2 }}>
            BUY fills only at or below its limit; SELL only at or above. A leg that does not qualify leaves the whole multi-leg AMO unfilled (all-or-none). The fill simulation uses the chain&apos;s last-traded price (LTP), not a bid/ask quote, so it is not a guaranteed executable price.
          </div>
          <div style={{ fontSize: 9.5, color: sessionReady ? C.gold : C.red, marginTop: 4, lineHeight: 1.5 }}>
            {sessionReady
              ? `Next verified session: ${amoSession.session_date} · ${amoSession.segment} · opens ${fmtIst(amoSession.opens_at)} IST · closes ${fmtIst(amoSession.closes_at)} IST`
              : amoSessionError || "Resolving the next verified session…"}
          </div>
        </div>
      )}

      <div style={{ display: "grid", gridTemplateColumns: "repeat(3, 1fr)", gap: "6px 12px", marginBottom: 10 }}>
        <ReviewMetric
          label={calc.netTotal > 0 ? "Net Debit" : calc.netTotal < 0 ? "Net Credit" : "Net Premium"}
          value={`₹${fmtIN(Math.abs(calc.netTotal), 2)}`}
          color={calc.netTotal > 0 ? C.gold : calc.netTotal < 0 ? C.green : C.text}
        />
        <ReviewMetric label="Max Loss" value={calc.maxLossUnlimited ? "Unlimited" : `−₹${fmtIN(Math.abs(calc.maxLoss), 2)}`} color={C.red} />
        <ReviewMetric label="Max Profit" value={calc.maxProfitUnlimited ? "Unlimited" : `+₹${fmtIN(calc.maxProfit, 2)}`} color={C.green} />
        <ReviewMetric
          label={calc.breakevens.length > 1 ? "Breakevens" : "Breakeven"}
          value={calc.breakevens.length ? calc.breakevens.map((b) => fmtIN(b)).join(" · ") : "—"}
          color={C.gold}
        />
        <ReviewMetric
          label="Reward / Risk"
          value={calc.rewardRiskUnlimited ? (calc.maxProfitUnlimited ? "Unlimited" : "N/A") : calc.rewardRisk != null ? calc.rewardRisk.toFixed(2) : "—"}
          color={calc.rewardRiskUnlimited ? C.gold : C.text}
        />
        <ReviewMetric
          label="Premium ROI"
          value={calc.roiUnlimited ? "Unlimited" : calc.roi != null ? `${calc.roi >= 0 ? "+" : ""}${calc.roi.toFixed(1)}%` : "N/A"}
          color={calc.roiUnlimited ? C.gold : calc.roi != null && calc.roi >= 0 ? C.green : calc.roi != null ? C.red : C.text}
        />
      </div>

      {/* Phase 6.2: analytical capital section. Broker Margin and Estimated
          Capital are INDEPENDENT values — an unavailable broker margin is
          never replaced by the analytical estimate (§2/§16). */}
      <div style={{ marginBottom: 10 }}>
        <div style={{ fontSize: 9.5, letterSpacing: 1, color: C.faint, marginBottom: 4 }}>CAPITAL</div>
        <div style={{ display: "grid", gridTemplateColumns: "repeat(3, 1fr)", gap: "6px 12px" }}>
          <ReviewMetric label="Premium Outlay" value={`₹${fmtIN(calc.premiumOutlay, 2)}`} color={C.gold} />
          <ReviewMetric
            label="Estimated Capital"
            value={capital.value == null ? "Unavailable" : `₹${fmtIN(capital.value, 2)}`}
            color={capital.value == null ? C.faint : C.text}
          />
          <ReviewMetric label="Broker Margin" value="Unavailable" color={C.faint} />
        </div>
        <div style={{ fontSize: 9, color: C.faint, letterSpacing: 0.4, marginTop: 2, display: "flex", gap: 12, flexWrap: "wrap" }}>
          <span>PREMIUM OUTLAY · CALCULATED</span>
          <span>{capitalBasisLine}</span>
          <span>BROKER MARGIN · BROKER REPORTED · LIVE REFRESH NOT PERFORMED IN BUILDER</span>
        </div>
        {capital.value == null && capital.warnings.length > 0 && (
          <div style={{ fontSize: 9, color: C.gold, marginTop: 2 }}>
            {capital.warnings.join(" · ")} — analytical capital unavailable, never fabricated
          </div>
        )}
        {capital.notes.length > 0 && (
          <div style={{ fontSize: 9, color: C.muted, marginTop: 2 }}>
            {capital.notes[0]}
          </div>
        )}
      </div>

      {/* Phase 6.3: returns at max profit (projected — never realized P&L). */}
      <div style={{ marginBottom: 10 }}>
        <div style={{ fontSize: 9.5, letterSpacing: 1, color: C.faint, marginBottom: 4 }}>RETURNS (AT MAX PROFIT · PROJECTED)</div>
        <div style={{ display: "grid", gridTemplateColumns: "repeat(2, 1fr)", gap: "6px 12px" }}>
          <ReviewMetric
            label="Return on Capital"
            value={fmtReviewPct(reviewReturns.returnOnCapital.value)}
            color={reviewReturns.returnOnCapital.value == null ? C.faint : reviewReturns.returnOnCapital.value >= 0 ? C.green : C.red}
          />
          <ReviewMetric
            label="Return on Risk Capital"
            value={fmtReviewPct(reviewReturns.returnOnRiskCapital.value)}
            color={reviewReturns.returnOnRiskCapital.value == null ? C.faint : reviewReturns.returnOnRiskCapital.value >= 0 ? C.green : C.red}
          />
        </div>
        <div style={{ fontSize: 9, color: C.faint, letterSpacing: 0.4, marginTop: 2 }}>
          RETURN ON CAPITAL ÷ ESTIMATED CAPITAL · RETURN ON RISK CAPITAL ÷ DEFINED MAX LOSS · AT MAX PROFIT, NOT REALIZED P&L
          {reviewReturns.returnOnCapital.warnings.length > 0 && (
            <span style={{ color: C.gold }}> · {reviewReturns.returnOnCapital.warnings.join(" · ")}</span>
          )}
        </div>
      </div>

      <div style={{ display: "flex", alignItems: "center", gap: 6, marginBottom: 8, flexWrap: "wrap" }}>
        {isAmo && (
          <span style={badge("AMO · NOT AN EXCHANGE ORDER", C.gold, "rgba(201,161,90,0.12)", "rgba(201,161,90,0.4)")}>
            Queued in StrikeNova · never sent to Upstox
          </span>
        )}
        <span
          style={
            marketOpen
              ? badge("🟢 MARKET OPEN — Orders Enabled", C.green, "rgba(76,175,125,0.12)", "rgba(76,175,125,0.35)")
              : marketClosed
                ? badge("🔴 MARKET CLOSED — Orders Disabled", C.red, "rgba(225,82,82,0.12)", "rgba(225,82,82,0.35)")
                : badge("🟡 UNABLE TO VERIFY — Orders Disabled", C.gold, "rgba(224,163,58,0.12)", "rgba(224,163,58,0.45)")
          }
        >
          {marketStatus ? (sessionStateLabel(marketStatus.session_state) ?? MARKET_STATUS_LABELS[marketStatus.status]) : "⏳ Checking market…"}
        </span>
        <span style={{ fontSize: 10.5, color: C.faint }}>
          {isAmo
            ? "market hours do not block an AMO — prices are re-read fresh at the scheduled session and the limits are checked then"
            : "final market check happens at execution time"}
        </span>
      </div>

      {!structural.valid && (
        <div style={{ marginBottom: 8 }}>
          {structural.issues.map((msg, i) => (
            <div key={i} style={{ fontSize: 11, color: C.red, lineHeight: 1.5 }}>
              {msg}
            </div>
          ))}
        </div>
      )}
      {structural.valid && execIssues.length > 0 && (
        <div style={{ marginBottom: 8 }}>
          {execIssues.map((msg, i) => (
            <div key={i} style={{ fontSize: 11, color: C.gold, lineHeight: 1.5 }}>
              {msg}
            </div>
          ))}
        </div>
      )}

      {isAmo && (
        <div style={{ marginBottom: 10, fontSize: 10.5, lineHeight: 1.6, color: C.muted, border: `1px solid rgba(201,161,90,0.45)`, borderRadius: 8, padding: "8px 10px", background: "rgba(201,161,90,0.05)" }}>
          <b style={{ color: C.gold }}>Queued in StrikeNova — not an exchange order.</b> This AMO is <b>never sent to Upstox</b> or any exchange, and it does not reserve a fill. It is simulated at the next verified session (if that session's fresh market data satisfies every limit); otherwise it stays queued and <b>expires at that session&apos;s close</b>. Prices can gap away from your limits overnight, so it may never fill. No position, cash, journal entry or P&amp;L exists unless it fills. You can cancel it while it is still queued.
        </div>
      )}

      {isAmo && !limitsPresent && (
        <div style={{ marginBottom: 8, fontSize: 11, color: C.red, lineHeight: 1.5 }}>
          Enter a LIMIT price greater than 0 for every leg.
        </div>
      )}

      {queueError && (
        <div style={{ marginBottom: 8, fontSize: 11, color: C.red, lineHeight: 1.5 }}>
          {queueError}
        </div>
      )}

      <div style={{ display: "flex", gap: 8, justifyContent: "flex-end" }}>
        <button
          onClick={onCancel}
          disabled={orderInFlight}
          style={{ fontSize: 11.5, fontWeight: 700, color: C.muted, background: C.surface2, border: `1px solid ${C.border}`, borderRadius: 8, padding: "8px 16px", cursor: orderInFlight ? "default" : "pointer", opacity: orderInFlight ? 0.5 : 1 }}
        >
          Cancel
        </button>
        <button
          onClick={onExecute}
          disabled={executeDim}
          title={executeTitle}
          style={{ fontSize: 11.5, fontWeight: 800, color: "#0B0E14", background: C.gold, border: "none", borderRadius: 8, padding: "8px 16px", cursor: executeDim ? "default" : "pointer", opacity: executeDim ? 0.6 : 1 }}
        >
          {orderInFlight ? (isAmo ? "Queuing…" : "Placing…") : isAmo ? "Queue Paper AMO" : "Execute Paper Trade"}
        </button>
      </div>
    </div>
  );
}

/* ---------- Issue #160: one queued/settled paper AMO record ---------- */

const AMO_STATUS_COLORS = {
  FILLED: C.green,
  REJECTED: C.red,
  EXPIRED: C.faint,
  CANCELLED: C.faint,
};

function AmoOrderCard({ order, cancelling, cancelDisabled, onCancel }) {
  // Unknown/pending statuses (QUEUED, PROCESSING) stay in the pending colour.
  const statusColor = AMO_STATUS_COLORS[order.status] ?? C.gold;
  const legs = order.legs ?? [];
  const timing = amoCardTiming(order);
  return (
    <div style={{ background: C.surface2, border: `1px solid ${C.border}`, borderRadius: 8, padding: "8px 10px" }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
        <div style={{ minWidth: 0 }}>
          <div style={{ fontSize: 11.5, fontWeight: 700 }}>
            {order.strategy_tag} · {order.symbol}
          </div>
          <div style={{ fontSize: 10, color: C.faint }}>
            {legs.length} leg{legs.length === 1 ? "" : "s"} · {order.order_type} · {order.time_in_force} · session {order.session_date}
          </div>
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: 6, flexShrink: 0 }}>
          <span
            style={{
              fontSize: 9.5,
              fontWeight: 700,
              letterSpacing: 0.6,
              color: statusColor,
              border: `1px solid ${statusColor}`,
              borderRadius: 999,
              padding: "1px 8px",
              whiteSpace: "nowrap",
            }}
          >
            {(AMO_STATUS_LABELS[order.status] ?? order.status).toUpperCase()}
          </span>
          {order.status === "QUEUED" && (
            <button
              onClick={onCancel}
              disabled={cancelDisabled}
              title="Cancel this queued paper AMO — a cancelled AMO never fills"
              style={{ fontSize: 10.5, color: C.red, background: "none", border: `1px solid ${C.border}`, borderRadius: 5, padding: "2px 8px", cursor: cancelDisabled ? "default" : "pointer", opacity: cancelDisabled ? 0.5 : 1 }}
            >
              {cancelling ? "Cancelling…" : "Cancel"}
            </button>
          )}
        </div>
      </div>
      <div style={{ display: "flex", flexWrap: "wrap", gap: "2px 10px", marginTop: 4, fontSize: 10.5, color: C.muted, fontVariantNumeric: "tabular-nums" }}>
        {legs.map((l, i) => (
          <span key={i}>
            <span style={{ fontWeight: 700, color: l.action === "buy" ? C.green : C.red }}>{l.action.toUpperCase()}</span>{" "}
            {fmtIN(l.strike_price)} {l.option_type === "call" ? "CE" : "PE"} ×{l.quantity} @ limit ₹{fmtIN(l.limit_price, 2)}
          </span>
        ))}
      </div>
      <div style={{ fontSize: 10, color: C.faint, marginTop: 3, lineHeight: 1.5 }}>
        {timing.lead} {fmtIst(order.scheduled_for)} IST · {timing.validity} {fmtIst(order.expires_at)} IST
        {order.amo_id ? ` · ref ${order.amo_id}` : ""}
        {order.attempt_count > 0 ? ` · ${order.attempt_count} attempt${order.attempt_count === 1 ? "" : "s"}` : ""}
      </div>
      <div style={{ fontSize: 10.5, color: order.status === "FILLED" ? C.green : C.muted, marginTop: 3, lineHeight: 1.5 }}>
        {amoStatusMessage(order)}
      </div>
      {/* Internal codes (AMO_LIMIT_NOT_MET, AMO_DAY_VALIDITY_EXPIRED, …) stay
          in the server event log/support trail; normal QUEUED, EXPIRED and
          CANCELLED states only show the plain-language message above. A
          REJECTED AMO keeps its reason so the user can act on it. */}
      {order.status === "REJECTED" && (order.failure_reason || order.failure_code) && (
        <div style={{ fontSize: 10, color: C.red, marginTop: 2 }}>
          {order.failure_reason || "The paper AMO was rejected before it could fill."}
          {order.failure_code ? ` · ${order.failure_code}` : ""}
        </div>
      )}
    </div>
  );
}

function ReviewMetric({ label, value, color }) {
  return (
    <div style={{ minWidth: 0 }}>
      <div style={{ fontSize: 9, letterSpacing: 0.8, color: C.faint }}>{label.toUpperCase()}</div>
      <div style={{ fontSize: 12, fontWeight: 700, color: color || C.text, marginTop: 1, whiteSpace: "nowrap", fontVariantNumeric: "tabular-nums" }}>{value}</div>
    </div>
  );
}


function SummaryBlock({ label, value, sub, color }) {
  return (
    <div style={{ background: C.surface, border: `1px solid ${C.border}`, borderRadius: 8, padding: "10px 12px", minWidth: 0 }}>
      <div style={{ fontSize: 9.5, letterSpacing: 1, color: C.faint }}>{label.toUpperCase()}</div>
      <div style={{ fontSize: fluid(13, 16), fontWeight: 800, color: color || C.text, marginTop: 2, whiteSpace: "nowrap" }}>{value}</div>
      {sub && <div style={{ fontSize: 10, color: C.muted, marginTop: 1 }}>{sub}</div>}
    </div>
  );
}

function StepperRow({ label, value, onDec, onInc, title }) {
  return (
    <div
      title={title}
      style={{ display: "flex", alignItems: "center", gap: 6, background: C.surface2, border: `1px solid ${C.border}`, borderRadius: 8, padding: "6px 10px", flex: 1, minWidth: 0 }}
    >
      <span style={{ fontSize: 10.5, fontWeight: 700, letterSpacing: 0.5, color: C.muted, marginRight: "auto" }}>{label}</span>
      <StepButton onClick={onDec}>−</StepButton>
      <span style={{ minWidth: 22, textAlign: "center", fontSize: 12.5, fontWeight: 700, fontVariantNumeric: "tabular-nums" }}>{value}</span>
      <StepButton onClick={onInc}>+</StepButton>
    </div>
  );
}

const STRIKE_MODES = [
  { value: "fixed", label: "Fixed Strike" },
  { value: "atm", label: "ATM" },
  { value: "atm_offset_steps", label: "ATM \u00b1 Steps" },
  { value: "atm_offset", label: "ATM \u00b1 \u20b9" },
  { value: "spot_offset", label: "Spot \u00b1 \u20b9" },
  { value: "delta", label: "Delta" },
];

const EXPIRY_MODES = [
  { value: "fixed", label: "Fixed Expiry" },
  { value: "current_week", label: "Current Week" },
  { value: "next_week", label: "Next Week" },
  { value: "monthly", label: "Monthly" },
  { value: "dte_range", label: "DTE Range" },
];

function AddLegForm({ onAdd, chainByStrike, strikesSorted, atmIndex }) {
  const [action, setAction] = useState("buy");
  const [type, setType] = useState("call");
  const [strike, setStrike] = useState("");
  const [qty, setQty] = useState(1);
  const [price, setPrice] = useState("");
  // Phase 6.8D: dynamic formula fields
  const [strikeMode, setStrikeMode] = useState("fixed");
  const [strikeOffset, setStrikeOffset] = useState("");
  const [targetDelta, setTargetDelta] = useState("");
  const [expiryMode, setExpiryMode] = useState("fixed");
  const [expiryDteMin, setExpiryDteMin] = useState("");
  const [expiryDteMax, setExpiryDteMax] = useState("");
  const [showFormula, setShowFormula] = useState(false);

  // Auto-fill the live premium whenever strike or type changes (manual edits
  // survive until one of those changes).
  useEffect(() => {
    if (!strike) return;
    const row = chainByStrike.get(Number(strike));
    const live = row ? (type === "call" ? row.call.ltp : row.put.ltp) : null;
    if (live != null) setPrice(String(live));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [strike, type]);

  const atmStrike = strikesSorted[Math.min(Math.max(atmIndex, 0), strikesSorted.length - 1)] ?? "";

  // When switching away from fixed strike mode, pre-fill the strike with ATM
  useEffect(() => {
    if (strikeMode !== "fixed" && !strike && atmStrike) {
      setStrike(String(atmStrike));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [strikeMode]);

  const isDynamic = strikeMode !== "fixed" || expiryMode !== "fixed";

  const submit = () => {
    const s = Number(strike);
    if (!s) return;
    const leg = {
      action,
      type,
      strike: s,
      qty: Math.max(1, Number(qty) || 1),
      price: Number(price) || 0,
    };
    // Phase 6.8D: include formula fields when dynamic
    if (isDynamic) {
      leg.strikeMode = strikeMode;
      leg.expiryMode = expiryMode;
      if (strikeMode === "atm_offset_steps" || strikeMode === "atm_offset" || strikeMode === "spot_offset") {
        leg.strikeOffset = Number(strikeOffset) || 0;
      }
      if (strikeMode === "delta" && targetDelta) {
        leg.targetDelta = Number(targetDelta);
      }
      if (expiryMode === "dte_range") {
        leg.expiryDteMin = Number(expiryDteMin) || 0;
        leg.expiryDteMax = Number(expiryDteMax) || 30;
      }
    }
    onAdd(leg);
  };

  const field = { background: C.surface2, color: C.text, border: `1px solid ${C.border}`, borderRadius: 4, padding: "4px 6px", fontSize: 11, width: 58 };
  const toggle = (active) => ({
    fontSize: 10.5,
    fontWeight: 700,
    padding: "4px 8px",
    borderRadius: 4,
    border: `1px solid ${active ? C.gold : C.border}`,
    background: active ? "rgba(201,161,90,0.1)" : "transparent",
    color: active ? C.gold : C.muted,
    cursor: "pointer",
  });
  const selectStyle = {
    ...field,
    width: "auto",
    minWidth: 90,
    cursor: "pointer",
    fontSize: 10.5,
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 8, marginTop: 12, background: C.surface2, border: `1px solid ${C.border}`, borderRadius: 8, padding: 10 }}>
      <div style={{ fontSize: 10, letterSpacing: 1, color: C.faint }}>ADD LEG MANUALLY</div>
      <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
        <button onClick={() => setAction(action === "buy" ? "sell" : "buy")} style={toggle(true)}>
          {action === "buy" ? "BUY" : "SELL"}
        </button>
        <button onClick={() => setType(type === "call" ? "put" : "call")} style={toggle(true)}>
          {type === "call" ? "CE" : "PE"}
        </button>
        <input type="number" value={strike} onChange={(e) => setStrike(e.target.value)} placeholder={atmStrike ? String(atmStrike) : "strike"} style={{ ...field, width: 84 }} />
        <label style={{ display: "flex", alignItems: "center", gap: 4, fontSize: 10.5, color: C.muted }}>
          Qty
          <input type="number" min={1} value={qty} onChange={(e) => setQty(Number(e.target.value))} style={{ ...field, width: 46 }} />
        </label>
        <label style={{ display: "flex", alignItems: "center", gap: 4, fontSize: 10.5, color: C.muted }}>
          Price
          <input type="number" step="0.05" value={price} onChange={(e) => setPrice(e.target.value)} style={{ ...field, width: 64 }} />
        </label>
        <button onClick={submit} style={{ fontSize: 11, fontWeight: 700, color: "#0B0E14", background: C.gold, border: "none", borderRadius: 6, padding: "6px 12px", cursor: "pointer" }}>
          Add Leg
        </button>
      </div>
      {/* Phase 6.8D: Formula toggle */}
      <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
        <button
          onClick={() => setShowFormula(!showFormula)}
          style={{ fontSize: 9.5, fontWeight: 600, color: showFormula ? C.gold : C.muted, background: "none", border: "none", cursor: "pointer", letterSpacing: 0.5 }}
        >
          {showFormula ? "\u25bc Formula" : "\u25b6 Formula"}
        </button>
        {isDynamic && (
          <span style={{ fontSize: 9, color: C.gold, background: "rgba(201,161,90,0.12)", padding: "2px 6px", borderRadius: 3 }}>
            DYNAMIC
          </span>
        )}
      </div>
      {/* Phase 6.8D: Formula controls */}
      {showFormula && (
        <div style={{ display: "flex", flexDirection: "column", gap: 6, padding: "8px 0", borderTop: `1px solid ${C.border}` }}>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
            <label style={{ fontSize: 10, color: C.muted, minWidth: 70 }}>Strike:</label>
            <select value={strikeMode} onChange={(e) => setStrikeMode(e.target.value)} style={selectStyle}>
              {STRIKE_MODES.map((m) => <option key={m.value} value={m.value}>{m.label}</option>)}
            </select>
            {(strikeMode === "atm_offset_steps" || strikeMode === "atm_offset" || strikeMode === "spot_offset") && (
              <label style={{ display: "flex", alignItems: "center", gap: 4, fontSize: 10.5, color: C.muted }}>
                Offset
                <input type="number" value={strikeOffset} onChange={(e) => setStrikeOffset(e.target.value)} placeholder="0" style={{ ...field, width: 60 }} />
              </label>
            )}
            {strikeMode === "delta" && (
              <label style={{ display: "flex", alignItems: "center", gap: 4, fontSize: 10.5, color: C.muted }}>
                Delta
                <input type="number" step="0.01" value={targetDelta} onChange={(e) => setTargetDelta(e.target.value)} placeholder="0.30" style={{ ...field, width: 60 }} />
              </label>
            )}
          </div>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
            <label style={{ fontSize: 10, color: C.muted, minWidth: 70 }}>Expiry:</label>
            <select value={expiryMode} onChange={(e) => setExpiryMode(e.target.value)} style={selectStyle}>
              {EXPIRY_MODES.map((m) => <option key={m.value} value={m.value}>{m.label}</option>)}
            </select>
            {expiryMode === "dte_range" && (
              <div style={{ display: "flex", gap: 4, alignItems: "center" }}>
                <label style={{ fontSize: 10.5, color: C.muted }}>
                  Min DTE
                  <input type="number" min={0} value={expiryDteMin} onChange={(e) => setExpiryDteMin(e.target.value)} placeholder="1" style={{ ...field, width: 46, marginLeft: 4 }} />
                </label>
                <label style={{ fontSize: 10.5, color: C.muted }}>
                  Max DTE
                  <input type="number" min={0} value={expiryDteMax} onChange={(e) => setExpiryDteMax(e.target.value)} placeholder="30" style={{ ...field, width: 46, marginLeft: 4 }} />
                </label>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
