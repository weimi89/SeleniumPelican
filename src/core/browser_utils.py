#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
瀏覽器初始化共用函式
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Optional, Tuple

import psutil
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import (
    WebDriverException,
    InvalidSessionIdException,
    NoSuchWindowException,
)
from webdriver_manager.chrome import ChromeDriverManager

from .logging_config import get_logger

# 所有模式都要停用的 Chrome 功能
# HttpsUpgrades、HttpsFirstBalancedModeAutoEnable：宅配通網站只提供 HTTP，
# 兩者缺一 Chrome 就會把網址自動改成 HTTPS，登入頁逾時打不開
DISABLED_CHROME_FEATURES = (
    "HttpsUpgrades",
    "HttpsFirstBalancedModeAutoEnable",
    "BlockInsecurePrivateNetworkRequests",
    "DownloadBubble",
    "DownloadBubbleV2",
    "Translate",
    "TranslateUI",
)

# 模組級別快取：避免每次初始化都重複檢測版本
_version_cache: dict[str, Optional[str]] = {}
_init_count: int = 0  # 追蹤初始化次數，用於減少重複日誌
_temp_user_data_dirs: list[str] = []  # 追蹤臨時 user-data-dir，用於清理


def cleanup_temp_user_data_dirs() -> None:
    """清理所有臨時的 Chrome user-data-dir 目錄"""
    global _temp_user_data_dirs
    for dir_path in _temp_user_data_dirs:
        try:
            if os.path.exists(dir_path):
                shutil.rmtree(dir_path, ignore_errors=True)
        except Exception:
            pass
    _temp_user_data_dirs.clear()


def _get_chrome_version(chrome_path: Optional[str] = None) -> Optional[str]:
    """取得 Chrome 瀏覽器版本號（使用快取）"""
    cache_key = f"chrome_{chrome_path or 'default'}"
    if cache_key in _version_cache:
        return _version_cache[cache_key]

    import re
    import subprocess
    version: Optional[str] = None
    try:
        if chrome_path and os.path.exists(chrome_path):
            result = subprocess.run([chrome_path, "--version"], capture_output=True, text=True, timeout=5)
        elif sys.platform == "darwin":
            result = subprocess.run(["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "--version"], capture_output=True, text=True, timeout=5)
        elif sys.platform == "win32":
            result = subprocess.run(["reg", "query", "HKEY_CURRENT_USER\\Software\\Google\\Chrome\\BLBeacon", "/v", "version"], capture_output=True, text=True, timeout=5)
            if result.returncode == 0:
                match = re.search(r'(\d+)\.', result.stdout)
                version = match.group(1) if match else None
            _version_cache[cache_key] = version
            return version
        else:
            # Linux: 嘗試多個可能的 Chrome/Chromium 執行檔名稱
            result = None
            for cmd in ["google-chrome", "chromium-browser", "chromium", "google-chrome-stable"]:
                try:
                    result = subprocess.run([cmd, "--version"], capture_output=True, text=True, timeout=5)
                    if result.returncode == 0:
                        break
                except FileNotFoundError:
                    continue
            if result is None or result.returncode != 0:
                _version_cache[cache_key] = None
                return None

        if result.returncode == 0:
            match = re.search(r'(\d+)\.', result.stdout)
            version = match.group(1) if match else None
    except Exception:
        pass

    _version_cache[cache_key] = version
    return version


def _get_chromedriver_version(driver_path: Optional[str] = None) -> Optional[str]:
    """取得 ChromeDriver 版本號（使用快取）"""
    cache_key = f"driver_{driver_path or 'default'}"
    if cache_key in _version_cache:
        return _version_cache[cache_key]

    import subprocess
    import shutil
    version: Optional[str] = None
    try:
        cmd: Optional[str] = None
        if driver_path and os.path.exists(driver_path):
            cmd = driver_path
        else:
            cmd = shutil.which("chromedriver")
        if not cmd:
            _version_cache[cache_key] = None
            return None

        result = subprocess.run([cmd, "--version"], capture_output=True, text=True, timeout=5)
        if result.returncode == 0:
            import re
            match = re.search(r'(\d+)\.', result.stdout)
            version = match.group(1) if match else None
    except Exception:
        pass

    _version_cache[cache_key] = version
    return version


def _check_version_compatibility(chrome_version: Optional[str], driver_version: Optional[str]) -> bool:
    """檢查 Chrome 和 ChromeDriver 版本是否兼容"""
    if not chrome_version or not driver_version:
        return False
    # 主版本號必須匹配
    return chrome_version == driver_version


# 本工具啟動的 ChromeDriver 會繼承此環境變數，清理遺留程序時以此認定歸屬；只看名稱會把同台主機上別的服務常駐的
# chromedriver 一併結束。ChromeDriver 啟動 Chrome 時會清掉環境變數，Chrome 與其 Helper 改由命令列的 selenium_chrome_ user-data-dir 認定
OWNER_ENV_MARKER = "SELENIUM_PLATFORM_BROWSER"


class BrowserDisconnectedError(Exception):
    """
    帳號流程結束時 ChromeDriver／Chrome 已中斷。

    此時的「無資料」或「只下載到一部分」都不可信，多帳號管理器收到後要重建瀏覽器並重跑該帳號。
    """


def _is_browser_process(proc: psutil.Process) -> bool:
    """
    ChromeDriver 或 Chrome／Chromium（含 Helper 子程序），只依程序名稱判斷。

    不可比對整段命令列：名稱含 chrome 的一般程式（例如 chrome_worker.py）會被當成瀏覽器，
    往上追父程序時越過它，把其他作業仍在用的 chromedriver 誤判為遺留而結束。
    """
    try:
        name = proc.name().lower()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False
    if name.endswith(".exe"):
        name = name[:-4]
    return name.startswith(("chromedriver", "chrome", "chromium", "google chrome"))


def _is_leftover_from_dead_run(proc: psutil.Process, current_user: str) -> bool:
    """
    前次執行被中斷後遺留的本工具瀏覽器程序（帶 OWNER_ENV_MARKER 或本工具的 user-data-dir）：
    往上找第一個非瀏覽器的父程序，已不存在或已被系統收養（pid 1、systemd、launchd）才算遺留。

    父程序還活著代表是同台主機上另一個抓取作業（其他站台、另一支爬蟲）正在用的瀏覽器，絕不能動。
    """
    try:
        if proc.username() != current_user:
            return False
        if not _is_browser_process(proc):
            return False
        owned = "selenium_chrome_" in " ".join(proc.cmdline())
        if not owned:
            try:
                owned = OWNER_ENV_MARKER in proc.environ()
            except (psutil.AccessDenied, OSError):
                owned = False
        if not owned:
            return False
        node = proc
        for _ in range(16):
            parent = node.parent()
            if parent is None:
                return True
            if _is_browser_process(parent):
                node = parent
                continue
            return parent.pid == 1 or parent.name().lower() in ("systemd", "launchd", "init")
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False
    return False


def _cleanup_headless_chrome() -> None:
    """
    結束本程式啟動的 Chrome／ChromeDriver，以及前次執行中斷後遺留的孤兒程序。

    只認「本程序的子孫」與「已無父程序的遺留者」：同一台主機常有多個站台的抓取作業同時執行，
    依名稱一律砍掉會讓別的作業的 ChromeDriver 消失，對方隨即出現 HTTPConnectionPool 連線被拒。
    """
    logger = get_logger("browser_utils")
    try:
        me = psutil.Process()
        current_user = me.username()
        targets = {p.pid: p for p in me.children(recursive=True) if _is_browser_process(p)}
        for proc in psutil.process_iter():
            if proc.pid not in targets and proc.pid != me.pid and _is_leftover_from_dead_run(proc, current_user):
                targets[proc.pid] = proc

        procs = list(targets.values())
        for proc in procs:
            try:
                proc.terminate()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        _, alive = psutil.wait_procs(procs, timeout=3)
        for proc in alive:
            try:
                proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
    except Exception as e:
        # 清理失敗不應阻止主流程（新瀏覽器使用獨立的 user-data-dir，不會與殘留程序衝突）
        logger.debug(f"進程清理時發生錯誤（可忽略）: {e}")


def _try_launch_chrome(
    chrome_options: Options,
    chrome_binary_path: Optional[str],
    chrome_version: Optional[str],
    logger: "ScrapingLogger",  # type: ignore[name-defined]
) -> Optional[WebDriver]:
    """嘗試使用三種方法啟動 Chrome，回傳成功的 driver 或 None"""
    driver: Optional[WebDriver] = None

    # 方法1: 嘗試使用 .env 中設定的 ChromeDriver 路徑
    chromedriver_path = os.getenv("CHROMEDRIVER_PATH")
    if chromedriver_path and os.path.exists(chromedriver_path):
        driver_version = _get_chromedriver_version(chromedriver_path)
        if not _check_version_compatibility(chrome_version, driver_version) and chrome_version and driver_version:
            logger.warning(
                f"⚠️ ChromeDriver 版本不匹配 (Chrome: {chrome_version}, Driver: {driver_version})，仍嘗試啟動",
                chromedriver_path=chromedriver_path,
            )
        try:
            service = Service(chromedriver_path)
            driver = webdriver.Chrome(service=service, options=chrome_options)
            logger.log_operation_success(
                "ChromeDriver 啟動",
                chromedriver_path=chromedriver_path,
                method="specified_path",
            )
            return driver
        except Exception as env_error:
            logger.warning(
                f"⚠️ 指定的 ChromeDriver 路徑失敗: {env_error}",
                chromedriver_path=chromedriver_path,
                error=str(env_error),
            )

    # 方法2: 嘗試使用系統 ChromeDriver
    if not driver:
        system_driver_version = _get_chromedriver_version()
        if not _check_version_compatibility(chrome_version, system_driver_version) and chrome_version and system_driver_version:
            logger.warning(
                f"⚠️ 系統 ChromeDriver 版本不匹配 (Chrome: {chrome_version}, Driver: {system_driver_version})，仍嘗試啟動"
            )
        try:
            if sys.platform == "win32":
                service = Service()
                service.creation_flags = 0x08000000  # CREATE_NO_WINDOW
            else:
                service = Service(log_path=os.devnull)
            driver = webdriver.Chrome(service=service, options=chrome_options)
            logger.log_operation_success("Chrome 啟動", method="system_chrome")
            return driver
        except Exception as system_error:
            logger.warning(
                f"⚠️ 系統 Chrome 失敗: {system_error}",
                method="system_chrome",
                error=str(system_error),
            )

    # 方法3: 最後嘗試 WebDriver Manager
    if not driver:
        try:
            import logging
            logging.getLogger("WDM").setLevel(logging.WARNING)
            driver_path = ChromeDriverManager().install()
            service = Service(driver_path)
            driver = webdriver.Chrome(service=service, options=chrome_options)
            logger.log_operation_success("Chrome 啟動", method="webdriver_manager")
            return driver
        except Exception as wdm_error:
            logger.error(
                f"⚠️ WebDriver Manager 也失敗: {wdm_error}",
                method="webdriver_manager",
                error=str(wdm_error),
            )

    return None


def init_chrome_browser(
    headless: bool = False,
    download_dir: Optional[str] = None,
    max_retries: int = 3,
    retry_delay: int = 2,
) -> Tuple[WebDriver, WebDriverWait]:
    """
    初始化 Chrome 瀏覽器（帶重試機制）

    Args:
        headless (bool): 是否使用無頭模式
        download_dir (str): 下載目錄路徑
        max_retries (int): 最大重試次數（預設 3）
        retry_delay (int): 基礎重試延遲秒數（實際延遲 = retry_delay * attempt）

    Returns:
        tuple: (driver, wait) WebDriver 實例和 WebDriverWait 實例

    重試邏輯：
    - 每次嘗試前：清理殘留 Chrome 進程 + 使用獨立 user-data-dir
    - 輪次 1：嘗試所有方法（CHROMEDRIVER_PATH → 系統 → WebDriver Manager）
    - 輪次 2+：增加等待延遲後重試
    """
    global _init_count, _temp_user_data_dirs
    _init_count += 1
    is_first_init = _init_count == 1

    logger = get_logger("browser_utils")
    if is_first_init:
        logger.info("🚀 啟動瀏覽器...", headless=headless, download_dir=download_dir)
    else:
        logger.debug("🚀 啟動瀏覽器...", headless=headless)

    # 偵測作業系統平台
    is_linux = sys.platform.startswith("linux")

    # 從環境變數讀取 Chrome 路徑（跨平台設定）
    chrome_binary_path = os.getenv("CHROME_BINARY_PATH")
    if chrome_binary_path:
        if not os.path.exists(chrome_binary_path):
            error_msg = f"Chrome 二進位檔案不存在: {chrome_binary_path}"
            if is_linux:
                error_msg += "\n💡 Ubuntu 系統建議安裝: sudo apt install chromium-browser"
            logger.critical(error_msg, chrome_path=chrome_binary_path, platform=sys.platform)
            raise FileNotFoundError(error_msg)

        if is_first_init:
            logger.info(
                f"🌐 使用指定 Chrome 路徑: {chrome_binary_path}", chrome_path=chrome_binary_path
            )
    else:
        if is_first_init:
            logger.warning(
                "⚠️ 未設定 CHROME_BINARY_PATH 環境變數，使用系統預設 Chrome", chrome_path="system_default"
            )

    # 取得 Chrome 版本供後續版本檢查使用
    chrome_version = _get_chrome_version(chrome_binary_path)
    if chrome_version:
        logger.debug(f"🔍 檢測到 Chrome 版本: {chrome_version}")
    else:
        logger.warning("⚠️ 無法偵測 Chrome 版本，將直接嘗試啟動")

    # 由本程序啟動的 ChromeDriver 會繼承此標記；清理遺留程序時據此判斷歸屬
    os.environ[OWNER_ENV_MARKER] = "1"

    # 初始化 Chrome 瀏覽器（帶重試機制）
    for attempt in range(1, max_retries + 1):
        # 每次嘗試前都清理殘留進程（包括第一次）
        if attempt == 1:
            logger.info("🧹 清理殘留的 Chrome/ChromeDriver 進程...")
        else:
            logger.warning(
                f"🔄 第 {attempt}/{max_retries} 次重試...",
                attempt=attempt,
                max_retries=max_retries,
            )
            logger.info("🧹 清理殘留的無頭 Chrome 進程...")
        _cleanup_headless_chrome()

        if attempt > 1:
            delay = retry_delay * attempt
            logger.info(f"⏳ 等待 {delay} 秒後重試...")
            time.sleep(delay)

        # 為每次嘗試建立獨立的 user-data-dir，避免 profile lock 衝突
        temp_user_data_dir = tempfile.mkdtemp(prefix="selenium_chrome_")
        _temp_user_data_dirs.append(temp_user_data_dir)

        # 每次嘗試都重新建立 Chrome 選項（因為 user-data-dir 不同）
        chrome_options = Options()
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-dev-shm-usage")
        chrome_options.add_argument("--window-size=1280,720")

        # 使用獨立的 user-data-dir，避免 Chrome profile lock 衝突
        chrome_options.add_argument(f"--user-data-dir={temp_user_data_dir}")

        # 隱藏 Chrome 警告訊息
        chrome_options.add_argument("--disable-logging")
        chrome_options.add_argument("--log-level=3")
        chrome_options.add_argument("--silent")
        chrome_options.add_argument("--disable-extensions")
        chrome_options.add_argument("--disable-gpu-sandbox")
        chrome_options.add_argument("--remote-debugging-port=0")
        chrome_options.add_experimental_option("excludeSwitches", ["enable-logging"])
        chrome_options.add_experimental_option("useAutomationExtension", False)

        # Chrome 只採用最後一個 --disable-features，分開寫會互相覆蓋，必須合併成一個參數
        disabled_features = list(DISABLED_CHROME_FEATURES)
        if is_linux:
            disabled_features.append("VizDisplayCompositor")
        chrome_options.add_argument(f"--disable-features={','.join(disabled_features)}")

        # Ubuntu/Linux 平台特定優化
        if is_linux:
            chrome_options.add_argument("--disable-software-rasterizer")
            chrome_options.add_argument("--disable-gpu")
            # 排程/cron 環境穩定性選項（無 DISPLAY、無 dbus 時也能正常啟動）
            chrome_options.add_argument("--disable-crash-reporter")
            chrome_options.add_argument("--disable-in-process-stack-traces")
            chrome_options.add_argument("--disable-background-networking")
            chrome_options.add_argument("--disable-default-apps")
            chrome_options.add_argument("--disable-renderer-backgrounding")
            chrome_options.add_argument("--disable-background-timer-throttling")
            chrome_options.add_argument("--disable-backgrounding-occluded-windows")
            chrome_options.add_argument("--disable-ipc-flooding-protection")
            chrome_options.add_argument("--disable-setuid-sandbox")
            if is_first_init and attempt == 1:
                logger.info("🐧 檢測到 Linux 環境，已套用 Ubuntu 優化 + 排程穩定性參數", platform="linux")

        # 如果設定為無頭模式，添加 headless 參數
        if headless:
            # Chrome 109+ 使用新版 headless 模式，更穩定且功能更完整
            chrome_options.add_argument("--headless=new")
            if is_linux:
                chrome_options.add_argument("--disable-software-rasterizer")
                if is_first_init and attempt == 1:
                    logger.info("🔧 已套用 Ubuntu 無頭模式記憶體優化", mode="headless", platform="linux")
            else:
                chrome_options.add_argument("--disable-gpu")
            if is_first_init and attempt == 1:
                logger.info("🔇 使用無頭模式（不顯示瀏覽器視窗）", mode="headless")
        else:
            if is_first_init and attempt == 1:
                logger.info("🖥️ 使用視窗模式（顯示瀏覽器）", mode="windowed")

        # 設定 Chrome 路徑
        if chrome_binary_path:
            chrome_options.binary_location = chrome_binary_path

        # 設定下載路徑和安全設定
        if download_dir:
            prefs = {
                "download.default_directory": str(download_dir),
                "download.prompt_for_download": False,
                "download.directory_upgrade": True,
                "safebrowsing.enabled": False,
                "safebrowsing.disable_download_protection": True,
                "profile.default_content_setting_values.automatic_downloads": 1,
                "profile.default_content_settings.popups": 0,
                "profile.content_settings.exceptions.automatic_downloads.*.setting": 1,
            }
            chrome_options.add_experimental_option("prefs", prefs)

            chrome_options.add_argument("--disable-web-security")
            chrome_options.add_argument("--allow-running-insecure-content")
            chrome_options.add_argument("--disable-blink-features=AutomationControlled")
            chrome_options.add_argument("--disable-component-extensions-with-background-pages")
            chrome_options.add_argument("--disable-default-apps")
            chrome_options.add_argument("--disable-client-side-phishing-detection")
            chrome_options.add_argument("--disable-hang-monitor")
            chrome_options.add_argument("--disable-prompt-on-repost")
            chrome_options.add_argument("--disable-background-timer-throttling")
            chrome_options.add_argument("--disable-renderer-backgrounding")
            chrome_options.add_argument("--disable-backgrounding-occluded-windows")
            chrome_options.add_argument("--force-color-profile=srgb")
            chrome_options.add_argument("--metrics-recording-only")
            chrome_options.add_argument("--disable-background-networking")
            chrome_options.add_argument("--disable-sync")
            chrome_options.add_argument("--no-first-run")
            chrome_options.add_argument("--safebrowsing-disable-auto-update")
            chrome_options.add_argument("--safebrowsing-disable-download-protection")
            if is_first_init and attempt == 1:
                logger.info("🔓 已配置瀏覽器允許不安全內容下載並關閉所有安全檢查", download_dir=download_dir)

        driver = _try_launch_chrome(chrome_options, chrome_binary_path, chrome_version, logger)
        if driver:
            # 設定頁面載入逾時，避免 driver.get() 卡住 120 秒（預設值）
            driver.set_page_load_timeout(60)
            wait = WebDriverWait(driver, 10)
            return driver, wait

        # 本次失敗，清理剛建立的臨時目錄
        try:
            if os.path.exists(temp_user_data_dir):
                shutil.rmtree(temp_user_data_dir, ignore_errors=True)
                _temp_user_data_dirs.remove(temp_user_data_dir)
        except (ValueError, Exception):
            pass

    # 所有重試都失敗
    if is_linux:
        error_msg = """所有方法都失敗，請檢查以下項目:
   1. 安裝 Chromium: sudo apt install chromium-browser chromium-chromedriver
   2. 設定 .env 檔案:
      CHROME_BINARY_PATH=/usr/bin/chromium-browser
      CHROMEDRIVER_PATH=/usr/bin/chromedriver
   3. 驗證安裝: chromium-browser --version && chromedriver --version
   4. 檢查權限: ls -la /usr/bin/chromium-browser /usr/bin/chromedriver"""
    else:
        error_msg = """所有方法都失敗，請檢查以下項目:
   1. 確認已安裝 Google Chrome 瀏覽器
   2. 手動下載 ChromeDriver 並設定到 .env 檔案: CHROMEDRIVER_PATH="C:\\path\\to\\chromedriver.exe"
   3. 或將 ChromeDriver 放入系統 PATH
   4. 執行以下命令清除緩存: rmdir /s "%USERPROFILE%\\.wdm" """

    logger.critical(
        f"❌ 無法啟動 Chrome 瀏覽器 (平台: {sys.platform})，已重試 {max_retries} 次",
        troubleshooting_steps=error_msg,
        platform=sys.platform,
        retries=max_retries,
    )
    raise Exception(f"無法啟動 Chrome 瀏覽器 (平台: {sys.platform})")


def check_browser_health(driver: Optional[WebDriver]) -> Tuple[bool, Optional[str]]:
    """
    檢查 Chrome 瀏覽器是否仍然存活且可回應

    使用輕量操作（current_url + title）偵測瀏覽器狀態，
    區分瀏覽器崩潰與一般操作錯誤。

    Args:
        driver: WebDriver 實例

    Returns:
        tuple: (is_alive: bool, error_msg: str 或 None)
    """
    if driver is None:
        return False, "driver 為 None"

    try:
        _ = driver.current_url
        _ = driver.title
        return True, None
    except (InvalidSessionIdException, NoSuchWindowException) as e:
        return False, f"瀏覽器 session 已失效: {e}"
    except WebDriverException as e:
        error_str = str(e).lower()
        crash_indicators = [
            "no such window",
            "no such session",
            "session not created",
            "chrome not reachable",
            "unable to connect",
            "target window already closed",
            "disconnected",
        ]
        if any(indicator in error_str for indicator in crash_indicators):
            return False, f"瀏覽器已崩潰: {e}"
        return True, None
    except Exception as e:
        return False, f"未知錯誤: {e}"
