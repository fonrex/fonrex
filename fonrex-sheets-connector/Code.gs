// =============================================================================
// Fonrex Sheets Connector — Code.gs
// Version : 1.1
// Documentation : https://docs.fonrex.io
//
// This script talks to YOUR self-hosted Fonrex instance. Google's servers cannot
// reach "localhost": expose the instance through a tunnel (zrok, Cloudflare
// Tunnel, Tailscale Funnel, ngrok…) and give the script its public HTTPS URL.
// See README.md.
// =============================================================================

// ---------------------------------------------------------------------------
// MENU
// ---------------------------------------------------------------------------

function onOpen() {
  SpreadsheetApp.getUi()
    .createMenu('Fonrex')
    .addItem('Configure Instance URL', 'configureInstanceUrl')
    .addItem('Configure API Key', 'configureApiKey')
    .addSeparator()
    .addItem('Refresh Fundamentals', 'refreshFundamentals')
    .addItem('Refresh DCF Valuations', 'refreshDCF')
    .addItem('Refresh Technical Indicators', 'refreshTechnicals')
    .addSeparator()
    .addItem('Add Ticker to Watchlist', 'promptAddTicker')
    .addItem('Open Fonrex Documentation', 'openDocs')
    .addToUi();
}

// ---------------------------------------------------------------------------
// 1. CONNECTION CONFIGURATION
// ---------------------------------------------------------------------------

/**
 * Menu: Fonrex > Configure Instance URL
 *
 * Stores the public HTTPS URL of your self-hosted Fonrex instance (the URL
 * printed by your tunnel) in the User Properties, like the API key.
 */
function configureInstanceUrl() {
  const ui = SpreadsheetApp.getUi();
  const response = ui.prompt(
    'Fonrex Instance URL',
    'Paste the public HTTPS URL of your Fonrex instance (the URL given by your tunnel), ' +
    'e.g. https://myfonrex.share.zrok.io :',
    ui.ButtonSet.OK_CANCEL
  );
  if (response.getSelectedButton() != ui.Button.OK) return;

  const url = _normalizeBaseUrl(response.getResponseText());
  const problem = _baseUrlProblem(url);
  if (problem) {
    ui.alert(problem);
    return;
  }
  PropertiesService.getUserProperties().setProperty('FONREX_BASE_URL', url);
  _updateConfigSheetStatus(false);
  ui.alert('Instance URL saved: ' + url);
}

/**
 * Trims the value and removes trailing slashes.
 *
 * @private
 */
function _normalizeBaseUrl(value) {
  return String(value || '').trim().replace(/\/+$/, '');
}

/**
 * Returns a message explaining why a URL cannot be used, or '' when it can.
 *
 * @private
 */
function _baseUrlProblem(url) {
  if (!url) return 'The URL is empty.';
  if (!/^https:\/\//i.test(url)) {
    return 'The URL must start with https:// — tunnels provide an HTTPS URL.';
  }
  if (/^https:\/\/(localhost|127\.|0\.0\.0\.0|\[::1\]|10\.|192\.168\.)/i.test(url)) {
    return 'Google Sheets runs on Google\'s servers and cannot reach a local address. ' +
      'Expose your instance through a tunnel and paste the public URL it gives you.';
  }
  return '';
}

/**
 * Returns the configured instance URL, or '' when none is configured.
 * A URL set in the Script Properties (by the owner of the file) is used as a
 * fallback for users who have not configured their own.
 *
 * @private
 */
function _getBaseUrl() {
  const own = PropertiesService.getUserProperties().getProperty('FONREX_BASE_URL');
  const shared = PropertiesService.getScriptProperties().getProperty('FONREX_BASE_URL');
  return _normalizeBaseUrl(own || shared);
}

/**
 * Tells the user what is missing before a refresh. Returns the API key when
 * the connection is fully configured, null otherwise.
 *
 * @private
 */
function _requireConnection() {
  if (!_getBaseUrl()) {
    SpreadsheetApp.getUi().alert(
      'Please configure your Fonrex instance URL first (Fonrex > Configure Instance URL).'
    );
    return null;
  }
  const apiKey = PropertiesService.getUserProperties().getProperty('FONREX_API_KEY');
  if (!apiKey) {
    SpreadsheetApp.getUi().alert('Please configure your API key first (Fonrex > Configure API Key).');
    return null;
  }
  return apiKey;
}

/**
 * Menu: Fonrex > Configure API Key
 *
 * Opens a dialog and stores the key in
 * PropertiesService.getUserProperties() — never in a cell,
 * never shared if the Sheet is shared with someone else
 * (User Properties are specific to each Google user,
 * not the document).
 */
function configureApiKey() {
  const ui = SpreadsheetApp.getUi();
  const response = ui.prompt(
    'Fonrex API Key',
    'Paste an API key of your Fonrex instance. Prefer a read-only key ' +
    '(FONREX_READ_ONLY_API_KEYS in the .env of the instance):',
    ui.ButtonSet.OK_CANCEL
  );
  if (response.getSelectedButton() == ui.Button.OK) {
    const key = response.getResponseText().trim();
    if (!key) {
      ui.alert('The key is empty.');
      return;
    }
    PropertiesService.getUserProperties().setProperty('FONREX_API_KEY', key);
    _updateConfigSheetStatus(false);
    ui.alert('API key saved successfully.');
  }
}

// ---------------------------------------------------------------------------
// 2. REFRESH FUNDAMENTALS
// ---------------------------------------------------------------------------

/**
 * Menu: Fonrex > Refresh Fundamentals
 *
 * Reads the list of tickers from the "Watchlist" sheet,
 * calls GET /fundamental/deep for each, and writes the results
 * into the "Fundamentals" sheet.
 */
function refreshFundamentals() {
  const apiKey = _requireConnection();
  if (!apiKey) return;

  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const watchlistSheet = ss.getSheetByName('Watchlist');
  const fundamentalsSheet = ss.getSheetByName('Fundamentals');

  if (!watchlistSheet || !fundamentalsSheet) {
    SpreadsheetApp.getUi().alert('Missing sheet: make sure "Watchlist" and "Fundamentals" sheets exist.');
    return;
  }

  const tickers = watchlistSheet.getRange('A2:A').getValues()
    .flat().filter(t => t !== '');

  if (tickers.length === 0) {
    SpreadsheetApp.getUi().alert('No tickers found in the Watchlist sheet (column A, starting row 2).');
    return;
  }

  const headers = [
    'Ticker', 'Name', 'Sector', 'Market Cap', 'P/E Ratio', 'PEG Ratio',
    'ROE', 'ROA', 'Dividend Yield', 'Debt/Equity', 'Net Debt/EBITDA',
    'Beta', '52W High', '52W Low', 'Last Updated'
  ];
  fundamentalsSheet.clearContents();
  fundamentalsSheet.getRange(1, 1, 1, headers.length).setValues([headers]);

  const rows = tickers.map(ticker => {
    try {
      const data = fetchFonrexEndpoint(`/fundamental/deep?ticker=${ticker}`, apiKey);
      return [
        ticker,
        data.asset_profile ? data.asset_profile.name : '',
        '', // Sector removed as it is not present in asset_profile of this endpoint
        data.highlights ? (data.highlights.market_cap ?? '') : '',
        data.highlights ? (data.highlights.pe_ratio ?? '') : '',
        data.highlights ? (data.highlights.peg_ratio ?? '') : '',
        data.highlights ? (data.highlights.roe ?? '') : '',
        data.highlights ? (data.highlights.roa ?? '') : '',
        data.highlights ? (data.highlights.dividend_yield ?? '') : '',
        data.highlights ? (data.highlights.debt_to_equity_ratio ?? '') : '',
        data.highlights ? (data.highlights.net_debt_to_ebitda ?? '') : '',
        data.highlights ? (data.highlights.beta ?? '') : '',
        data.highlights ? (data.highlights.week_52_high ?? '') : '',
        data.highlights ? (data.highlights.week_52_low ?? '') : '',
        new Date().toISOString(),
      ];
    } catch (e) {
      return [ticker, 'ERROR: ' + e.message, '', '', '', '', '', '', '', '', '', '', '', '', new Date().toISOString()];
    }
  });

  if (rows.length > 0) {
    fundamentalsSheet.getRange(2, 1, rows.length, headers.length).setValues(rows);
  }

  _updateConfigSheetStatus();
  SpreadsheetApp.getActiveSpreadsheet().toast(`Fundamentals refreshed for ${tickers.length} ticker(s).`, 'Fonrex', 4);
}

// ---------------------------------------------------------------------------
// 3. REFRESH DCF VALUATIONS
// ---------------------------------------------------------------------------

/**
 * Menu: Fonrex > Refresh DCF Valuations
 *
 * IMPORTANT: NEVER writes a textual "verdict" field
 * ("UNDERVALUED"/"OVERVALUED") in the sheet — only the
 * raw numeric values (intrinsic_value, current_price,
 * wacc, upside_downside_pct). The user sees the numbers
 * and draws their own conclusions; Fonrex makes no
 * recommendations in this connector.
 */
function refreshDCF() {
  const apiKey = _requireConnection();
  if (!apiKey) return;

  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const watchlistSheet = ss.getSheetByName('Watchlist');
  const dcfSheet = ss.getSheetByName('DCF');

  if (!watchlistSheet || !dcfSheet) {
    SpreadsheetApp.getUi().alert('Missing sheet: make sure "Watchlist" and "DCF" sheets exist.');
    return;
  }

  const tickers = watchlistSheet.getRange('A2:A').getValues()
    .flat().filter(t => t !== '');

  if (tickers.length === 0) {
    SpreadsheetApp.getUi().alert('No tickers found in the Watchlist sheet.');
    return;
  }

  const headers = [
    'Ticker', 'Consensus Value', 'Current Price',
    'Consensus Upside %', 'WACC', 'FCF Value', 'Last Calculated'
  ];
  dcfSheet.clearContents();
  dcfSheet.getRange(1, 1, 1, headers.length).setValues([headers]);

  const rows = tickers.map(ticker => {
    try {
      const data = fetchFonrexEndpoint(`/dcf/${ticker}`, apiKey);
      return [
        ticker,
        data.consensus_value ?? '',
        data.current_price ?? '',
        data.consensus_upside_pct ?? '',
        data.wacc ?? '',
        data.models ? (data.models.fcf ?? '') : '',
        new Date().toISOString(),
      ];
    } catch (e) {
      return [ticker, 'ERROR: ' + e.message, '', '', '', '', new Date().toISOString()];
    }
  });

  if (rows.length > 0) {
    dcfSheet.getRange(2, 1, rows.length, headers.length).setValues(rows);
  }

  _updateConfigSheetStatus();
  SpreadsheetApp.getActiveSpreadsheet().toast(`DCF valuations refreshed for ${tickers.length} ticker(s).`, 'Fonrex', 4);
}

// ---------------------------------------------------------------------------
// 4. REFRESH TECHNICAL INDICATORS
// ---------------------------------------------------------------------------

/**
 * Menu: Fonrex > Refresh Technical Indicators
 *
 * Calls GET /technical?ticker={ticker} for each ticker
 * in the watchlist and writes the results into the "Technicals" sheet.
 * Only raw values are written — no textual interpretation
 * ("Bullish", "Bearish") is automatically inserted.
 */
function refreshTechnicals() {
  const apiKey = _requireConnection();
  if (!apiKey) return;

  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const watchlistSheet = ss.getSheetByName('Watchlist');
  const techSheet = ss.getSheetByName('Technicals');

  if (!watchlistSheet || !techSheet) {
    SpreadsheetApp.getUi().alert('Missing sheet: make sure "Watchlist" and "Technicals" sheets exist.');
    return;
  }

  const tickers = watchlistSheet.getRange('A2:A').getValues()
    .flat().filter(t => t !== '');

  if (tickers.length === 0) {
    SpreadsheetApp.getUi().alert('No tickers found in the Watchlist sheet.');
    return;
  }

  const headers = [
    'Ticker', 'RSI (14)', 'MACD', 'MACD Signal', 'MACD Hist',
    'SMA 50', 'SMA 200', 'EMA 20', 'Bollinger Upper', 'Bollinger Lower',
    'ATR (14)', 'Last Updated'
  ];
  techSheet.clearContents();
  techSheet.getRange(1, 1, 1, headers.length).setValues([headers]);

  const rows = tickers.map(ticker => {
    try {
      const data = fetchFonrexEndpoint(`/technical/${ticker}/multi?indicators=rsi,macd,sma_50,sma_200,ema_20,bbands,atr`, apiKey);
      
      const getVal = (indKey, sIdx = 0) => {
        try {
          const vals = data.indicators[indKey].series[sIdx].values;
          if (vals.length === 0) return '';
          return vals[vals.length - 1].v ?? '';
        } catch(e) { return ''; }
      };

      return [
        ticker,
        getVal('rsi', 0),
        getVal('macd', 0),
        getVal('macd', 2),
        getVal('macd', 1),
        getVal('sma_50', 0),
        getVal('sma_200', 0),
        getVal('ema_20', 0),
        getVal('bbands', 2), // Upper
        getVal('bbands', 0), // Lower
        getVal('atr', 0),
        new Date().toISOString(),
      ];
    } catch (e) {
      return [ticker, 'ERROR: ' + e.message, '', '', '', '', '', '', '', '', '', new Date().toISOString()];
    }
  });

  if (rows.length > 0) {
    techSheet.getRange(2, 1, rows.length, headers.length).setValues(rows);
  }

  _updateConfigSheetStatus();
  SpreadsheetApp.getActiveSpreadsheet().toast(`Technical indicators refreshed for ${tickers.length} ticker(s).`, 'Fonrex', 4);
}

// ---------------------------------------------------------------------------
// 5. CUSTOM FUNCTIONS (usable as formulas in cells)
// ---------------------------------------------------------------------------

/**
 * =FONREX_PE("AIR.PA") — Returns the P/E ratio of a ticker.
 *
 * Documented limitation: Apps Script custom functions are cached
 * for 30 minutes by Google. For fresh data, use the
 * "Refresh Fundamentals" menu button instead of this formula.
 *
 * @param {string} ticker The stock symbol (e.g. AIR.PA, AAPL)
 * @return {number|string} The P/E ratio or an error message
 * @customfunction
 */
function FONREX_PE(ticker) {
  const apiKey = PropertiesService.getUserProperties().getProperty('FONREX_API_KEY');
  if (!apiKey) return 'Configure API key first (Fonrex menu)';
  try {
    const data = fetchFonrexEndpoint(`/fundamental?ticker=${ticker}`, apiKey);
    return data.highlights ? data.highlights.pe_ratio : 'N/A';
  } catch (e) {
    return 'Error: ' + e.message;
  }
}

/**
 * =FONREX_DIVIDEND_YIELD("AIR.PA") — Returns the dividend yield of a ticker.
 *
 * @param {string} ticker The stock symbol
 * @return {number|string} The dividend yield (decimal, e.g. 0.032 = 3.2%) or an error message
 * @customfunction
 */
function FONREX_DIVIDEND_YIELD(ticker) {
  const apiKey = PropertiesService.getUserProperties().getProperty('FONREX_API_KEY');
  if (!apiKey) return 'Configure API key first';
  try {
    const data = fetchFonrexEndpoint(`/fundamental?ticker=${ticker}`, apiKey);
    return data.highlights ? data.highlights.dividend_yield : 'N/A';
  } catch (e) {
    return 'Error: ' + e.message;
  }
}

/**
 * =FONREX_INTRINSIC_VALUE("AIR.PA") — Returns the DCF consensus value.
 *
 * Note: this value is an analytical model result, not a
 * buy or sell recommendation.
 *
 * @param {string} ticker The stock symbol
 * @return {number|string} The consensus value or an error message
 * @customfunction
 */
function FONREX_INTRINSIC_VALUE(ticker) {
  const apiKey = PropertiesService.getUserProperties().getProperty('FONREX_API_KEY');
  if (!apiKey) return 'Configure API key first';
  try {
    const data = fetchFonrexEndpoint(`/dcf/${ticker}`, apiKey);
    return data.consensus_value;
  } catch (e) {
    return 'Error: ' + e.message;
  }
}

/**
 * =FONREX_RSI("AAPL") — Returns the 14-period RSI of a ticker.
 *
 * @param {string} ticker The stock symbol
 * @return {number|string} The RSI (14) or an error message
 * @customfunction
 */
function FONREX_RSI(ticker) {
  const apiKey = PropertiesService.getUserProperties().getProperty('FONREX_API_KEY');
  if (!apiKey) return 'Configure API key first';
  try {
    const data = fetchFonrexEndpoint(`/technical/${ticker}/multi?indicators=rsi`, apiKey);
    const ind = data.indicators['rsi'];
    if (ind && ind.series && ind.series[0] && ind.series[0].values.length > 0) {
      const vals = ind.series[0].values;
      return vals[vals.length - 1].v ?? 'N/A';
    }
    return 'N/A';
  } catch (e) {
    return 'Error: ' + e.message;
  }
}

// The metrics of FONREX_RISK and the field of the answer of /risk/{ticker} each reads.
const FONREX_RISK_FIELDS = {
  return: 'annualized_return',
  volatility: 'annualized_volatility',
  max_drawdown: 'max_drawdown',
  calmar: 'calmar_ratio',
  var: 'historical_var',
  cvar: 'historical_cvar',
  sharpe: 'sharpe_ratio',
  sortino: 'sortino_ratio',
  risk_free_rate: 'risk_free_rate',
};

/**
 * =FONREX_RISK("AIR.PA", "sharpe", 3) — Returns one risk metric of a ticker,
 * measured on its daily prices stored in your instance.
 *
 * Every figure is a ratio (0.2 = 20 %); losses (drawdown, VaR, CVaR) are
 * negative. VaR and CVaR are historical, at 95 % confidence. Sharpe and Sortino
 * use the short-term rate of the currency of the ticker; without one the cell
 * says why.
 *
 * @param {string} ticker The stock symbol (e.g. AIR.PA, AAPL)
 * @param {string} metric volatility (default), return, max_drawdown, calmar, var, cvar, sharpe, sortino or risk_free_rate
 * @param {number} years Years of daily prices measured, 1 to 10 (default 3)
 * @return {number|string} The metric or a message
 * @customfunction
 */
function FONREX_RISK(ticker, metric, years) {
  const apiKey = PropertiesService.getUserProperties().getProperty('FONREX_API_KEY');
  if (!apiKey) return 'Configure API key first';
  const name = String(metric || 'volatility').trim().toLowerCase();
  const field = FONREX_RISK_FIELDS[name];
  if (!field) {
    return 'Unknown metric: use ' + Object.keys(FONREX_RISK_FIELDS).join(', ');
  }
  const span = years ? Math.round(Number(years)) : 3;
  if (!(span >= 1 && span <= 10)) return 'Years must be between 1 and 10';
  try {
    const data = fetchFonrexEndpoint(
      `/risk/${encodeURIComponent(ticker)}?years=${span}`, apiKey
    );
    let value = data[field];
    if (field === 'max_drawdown') value = value ? value.value : null;
    if (field === 'risk_free_rate') value = value ? value.mean : null;
    if (value !== null && value !== undefined) return value;
    const rate = data.risk_free_rate;
    const needsRate = ['sharpe', 'sortino', 'risk_free_rate'].indexOf(name) >= 0;
    return needsRate && rate && rate.reason ? 'N/A: ' + rate.reason : 'N/A';
  } catch (e) {
    return 'Error: ' + e.message;
  }
}

// The families of /ratios/{ticker}, where FONREX_RATIO looks for a ratio.
const FONREX_RATIO_FAMILIES = ['profitability', 'liquidity', 'efficiency', 'solvency', 'valuation'];
// The scores of FONREX_SCORE and the field of the answer of /scores/{ticker} each reads.
const FONREX_SCORE_FIELDS = {
  piotroski: 'piotroski',
  altman: 'altman_z_double_prime',
  altman_original: 'altman_z_original',
  beneish: 'beneish',
  ohlson: 'ohlson',
};

/** The fiscal year of an answer of /ratios or /scores: the latest, or the one ending in `year`. */
function fonrexFiscalYear_(data, year) {
  const years = data.years || [];
  if (!year) return years[0];
  const wanted = String(Math.round(Number(year)));
  return years.find((item) => String(item.period_end).slice(0, 4) === wanted);
}

/**
 * =FONREX_RATIO("AIR.PA", "roe", 2025) — Returns one financial ratio of a ticker
 * for a fiscal year, computed in your instance from its stored statements.
 *
 * Ratios (margins, returns, yields) are fractions (0.2 = 20 %); turnovers and
 * coverages are multiples; dso, dio, dpo and cash_conversion_cycle are days.
 * A ratio that cannot be measured says why. A year not published yet gives the
 * ratios on the analysts' estimates: eps, pe, peg, ps, market_cap,
 * enterprise_value, ev_sales.
 *
 * @param {string} ticker The stock symbol (e.g. AIR.PA, AAPL)
 * @param {string} ratio  e.g. gross_margin, net_margin, roe, roic, current_ratio, dso, debt_to_equity, pe, ev_ebitda
 * @param {number} year   Year the fiscal year ends in (default: the latest stored)
 * @return {number|string} The ratio or a message
 * @customfunction
 */
function FONREX_RATIO(ticker, ratio, year) {
  const apiKey = PropertiesService.getUserProperties().getProperty('FONREX_API_KEY');
  if (!apiKey) return 'Configure API key first';
  const name = String(ratio || '').trim().toLowerCase();
  if (!name) return 'Name a ratio (e.g. roe)';
  try {
    const data = fetchFonrexEndpoint(
      `/ratios/${encodeURIComponent(ticker)}?years=${year ? 10 : 1}`, apiKey
    );
    // A year not published yet is read from the analysts' estimates.
    const fiscal = fonrexFiscalYear_(data, year) ||
      (year ? fonrexFiscalYear_({ years: data.estimates }, year) : undefined);
    if (!fiscal) return 'N/A: no fiscal year ending in ' + year;
    for (const family of FONREX_RATIO_FAMILIES) {
      const measure = (fiscal[family] || {})[name];
      if (measure) {
        if (measure.value !== null && measure.value !== undefined) return measure.value;
        return 'N/A: ' + (measure.reason || 'not measured');
      }
    }
    // A ratio of the published years that no estimate allows (roe, ev_ebitda...).
    const published = (data.years || [])[0] || {};
    if (FONREX_RATIO_FAMILIES.some((family) => (published[family] || {})[name])) {
      return 'N/A: not estimated';
    }
    return 'Unknown ratio: ' + name;
  } catch (e) {
    return 'Error: ' + e.message;
  }
}

/**
 * =FONREX_SCORE("AIR.PA", "piotroski", 2025) — Returns one quality or distress
 * score of a ticker for a fiscal year, computed in your instance.
 *
 * altman is the Z'' score (for every non-financial company), altman_original
 * the 1968 Z score (on the market value). A score that cannot be measured says
 * why (a missing component, a bank or an insurer).
 *
 * @param {string} ticker The stock symbol (e.g. AIR.PA, AAPL)
 * @param {string} score  piotroski (default), altman, altman_original, beneish or ohlson
 * @param {number} year   Year the fiscal year ends in (default: the latest stored)
 * @return {number|string} The score or a message
 * @customfunction
 */
function FONREX_SCORE(ticker, score, year) {
  const apiKey = PropertiesService.getUserProperties().getProperty('FONREX_API_KEY');
  if (!apiKey) return 'Configure API key first';
  const name = String(score || 'piotroski').trim().toLowerCase();
  const field = FONREX_SCORE_FIELDS[name];
  if (!field) {
    return 'Unknown score: use ' + Object.keys(FONREX_SCORE_FIELDS).join(', ');
  }
  try {
    const data = fetchFonrexEndpoint(
      `/scores/${encodeURIComponent(ticker)}?years=${year ? 10 : 1}`, apiKey
    );
    const fiscal = fonrexFiscalYear_(data, year);
    if (!fiscal) return 'N/A: no fiscal year ending in ' + year;
    const result = fiscal[field] || {};
    if (result.value !== null && result.value !== undefined) return result.value;
    return 'N/A: ' + (result.reason || 'not measured');
  } catch (e) {
    return 'Error: ' + e.message;
  }
}

// ---------------------------------------------------------------------------
// 6. UTILITIES
// ---------------------------------------------------------------------------

/**
 * Centralized wrapper for all calls to the Fonrex API.
 * Handles authentication, JSON parsing, and HTTP errors
 * in a readable way for non-technical users.
 *
 * @param {string} path   Endpoint path (e.g. /fundamental/deep?ticker=AIR.PA)
 * @param {string} apiKey API key of your Fonrex instance
 * @return {Object} Parsed JSON object of the response
 */
function fetchFonrexEndpoint(path, apiKey) {
  const baseUrl = _getBaseUrl();
  if (!baseUrl) {
    throw new Error('Configure your instance URL first (Fonrex > Configure Instance URL)');
  }

  let response;
  try {
    response = UrlFetchApp.fetch(baseUrl + path, {
      method: 'get',
      headers: {
        'Authorization': 'Bearer ' + apiKey,
        // Ask the tunnel to forward the request instead of showing its
        // browser warning page (zrok and ngrok respectively).
        'skip_zrok_interstitial': '1',
        'ngrok-skip-browser-warning': '1',
      },
      muteHttpExceptions: true,
    });
  } catch (e) {
    throw new Error('Instance unreachable — check that the tunnel is running');
  }

  const code = response.getResponseCode();
  if (code === 401) {
    throw new Error('Missing API key');
  }
  if (code === 403) {
    throw new Error('API key refused by your instance');
  }
  if (code === 404) {
    throw new Error('Ticker not found');
  }
  if (code >= 500) {
    throw new Error('Instance error or tunnel down (status ' + code + ')');
  }
  if (code >= 400) {
    throw new Error('API request failed with status ' + code);
  }

  try {
    return JSON.parse(response.getContentText());
  } catch (e) {
    // A tunnel answers with an HTML page when the instance behind it is down.
    throw new Error('The tunnel answered instead of Fonrex — check that the instance is running');
  }
}

/**
 * Adds a ticker to the Watchlist via the menu.
 * The ticker is normalized to uppercase before insertion.
 */
function promptAddTicker() {
  const ui = SpreadsheetApp.getUi();
  const response = ui.prompt(
    'Add Ticker',
    'Enter a ticker symbol (e.g. AIR.PA, AAPL):',
    ui.ButtonSet.OK_CANCEL
  );
  if (response.getSelectedButton() == ui.Button.OK) {
    const ticker = response.getResponseText().trim().toUpperCase();
    if (!ticker) return;
    const sheet = SpreadsheetApp.getActiveSpreadsheet().getSheetByName('Watchlist');
    sheet.appendRow([ticker]);
    SpreadsheetApp.getActiveSpreadsheet().toast(`${ticker} added to your Watchlist.`, 'Fonrex', 3);
  }
}

/**
 * Opens the Fonrex documentation in a new browser tab.
 */
function openDocs() {
  const html = HtmlService.createHtmlOutput(
    '<script>window.open("https://docs.fonrex.io");google.script.host.close();</script>'
  );
  SpreadsheetApp.getUi().showModalDialog(html, 'Opening documentation...');
}

/**
 * Updates the Config sheet with the current status (configured key,
 * last refresh date). Automatically called after each
 * refresh and after saving the key.
 *
 * @private
 */
function _updateConfigSheetStatus(updateTimestamp = true) {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const configSheet = ss.getSheetByName('Config');
  if (!configSheet) return;

  const apiKey = PropertiesService.getUserProperties().getProperty('FONREX_API_KEY');
  const statusCell = configSheet.getRange('B3');
  if (!_getBaseUrl()) {
    statusCell.setValue('❌ Instance URL not configured');
  } else {
    statusCell.setValue(apiKey ? '✅ Instance URL and API key configured' : '❌ API Key not configured');
  }

  if (updateTimestamp) {
    const lastRefreshCell = configSheet.getRange('B5');
    lastRefreshCell.setValue(new Date().toUTCString());
  }
}
