import os
import sys
import json
import re
import time
import argparse
from datetime import datetime, timezone
from pathlib import Path

import solcx
from web3 import Web3
from web3.exceptions import TransactionNotFound

try:
    from web3.exceptions import Web3RPCError, ExtraDataLengthError
except ImportError:
    class Web3RPCError(Exception):
        pass

    class ExtraDataLengthError(Exception):
        pass


# --- تنظیمات پیش‌فرض (قابل بازنویسی از طریق networks.json یا formula.json) ---
DEFAULT_SOLC_VERSION = "0.8.20"
DEFAULT_EVM_VERSION = "shanghai"
DEFAULT_OPTIMIZER = {"enabled": False, "runs": 200}
DEFAULT_GAS_BUFFER = 1.30
DEFAULT_FEE_MULTIPLIER = 1.50
DEFAULT_PRIORITY_FEE_GWEI = 1.0
DEFAULT_TX_TIMEOUT = 300
DEFAULT_RPC_TIMEOUT = 60
DEFAULT_STEP_DELAY = 3

_INSTALLED_SOLC_CACHE = set()


# --- ۱. توابع کمکی کامپایلر و شبکه ---

def ensure_solc(version: str):
    """نسخه مورد نیاز کامپایلر Solc را در صورت نبود نصب و فعال می‌کند."""
    if version not in _INSTALLED_SOLC_CACHE:
        installed = [str(v) for v in solcx.get_installed_solc_versions()]
        if version not in installed:
            print(f"⬇️ در حال دانلود و نصب Solc نسخه {version}...")
            solcx.install_solc(version)
        _INSTALLED_SOLC_CACHE.add(version)
    solcx.set_solc_version(version)


def detect_solc_version(source_code: str, fallback: str = DEFAULT_SOLC_VERSION) -> str:
    """در صورت قید شدن نسخه دقیق در pragma (مثلاً pragma solidity 0.8.24;) آن را تشخیص می‌دهد."""
    exact_match = re.search(r"pragma\s+solidity\s+(\d+\.\d+\.\d+)\s*;", source_code)
    if exact_match:
        return exact_match.group(1)
    return fallback


def inject_poa_middleware(web3: Web3):
    """سازگار با هر دو نسخه web3.py v6 و v7 برای شبکه‌های PoA."""
    try:
        from web3.middleware import ExtraDataToPOAMiddleware
        web3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
        print("🛡️ میدل‌ویر PoA (v7) تزریق شد.")
    except ImportError:
        try:
            from web3.middleware import geth_poa_middleware
            web3.middleware_onion.inject(geth_poa_middleware, layer=0)
            print("🛡️ میدل‌ویر PoA (v6) تزریق شد.")
        except ImportError:
            print("⚠️ امکان تزریق PoA middleware وجود ندارد؛ ادامه بدون تغییر.")


def load_network_config(network_id: str, networks_file: str = "networks.json") -> dict:
    """پیکربندی شبکه را از فایل JSON می‌خواند."""
    if not os.path.exists(networks_file):
        raise FileNotFoundError(f"فایل '{networks_file}' پیدا نشد.")

    with open(networks_file, "r", encoding="utf-8") as f:
        networks = json.load(f)

    selected = next((net for net in networks if net.get("id") == network_id), None)
    if not selected:
        available = ", ".join(net.get("id", "?") for net in networks)
        raise ValueError(f"شبکه '{network_id}' در '{networks_file}' پیدا نشد. شبکه‌های موجود: {available}")
    return selected


def connect_web3(network_config: dict) -> tuple[Web3, bool]:
    """با پشتیبانی از چند RPC جایگزین، تایم‌اوت و تشخیص خودکار EIP-1559 و PoA به شبکه وصل می‌شود."""
    rpc_candidates = []
    if network_config.get("rpc_url"):
        rpc_candidates.append(network_config["rpc_url"])
    if isinstance(network_config.get("rpc_urls"), list):
        for url in network_config["rpc_urls"]:
            if url not in rpc_candidates:
                rpc_candidates.append(url)

    if not rpc_candidates:
        raise ValueError("هیچ rpc_url یا rpc_urls برای شبکه تعریف نشده است.")

    rpc_timeout = int(network_config.get("rpc_timeout", DEFAULT_RPC_TIMEOUT))
    web3 = None
    connected_url = None

    for url in rpc_candidates:
        print(f"🌍 در حال اتصال به {network_config.get('displayName', network_config['id'])} ({url})...")
        candidate = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": rpc_timeout}))
        try:
            if candidate.is_connected():
                web3 = candidate
                connected_url = url
                break
        except Exception as e:
            print(f"⚠️ خطا در اتصال به {url}: {e}")

    if web3 is None:
        raise ConnectionError("اتصال به هیچ‌یک از RPCهای شبکه برقرار نشد.")

    if network_config.get("is_poa", False):
        inject_poa_middleware(web3)

    # اعتبارسنجی Chain ID
    expected_chain_id = int(network_config["chain_id"])
    actual_chain_id = web3.eth.chain_id
    if actual_chain_id != expected_chain_id:
        raise ValueError(
            f"عدم تطابق Chain ID! در networks.json مقدار {expected_chain_id} ثبت شده اما RPC مقدار {actual_chain_id} برگرداند."
        )

    # تشخیص PoA و EIP-1559 از آخرین بلاک
    try:
        latest_block = web3.eth.get_block("latest")
    except ExtraDataLengthError:
        inject_poa_middleware(web3)
        latest_block = web3.eth.get_block("latest")
    except Exception as e:
        if "extraData" in str(e):
            inject_poa_middleware(web3)
            latest_block = web3.eth.get_block("latest")
        else:
            raise

    force_legacy = bool(network_config.get("force_legacy", False))
    supports_eip1559 = (
        not force_legacy
        and "baseFeePerGas" in latest_block
        and latest_block["baseFeePerGas"] is not None
    )

    print(f"✅ متصل شد ({connected_url}) | Chain ID: {actual_chain_id} | EIP-1559: {supports_eip1559}")
    return web3, supports_eip1559


def load_account(web3: Web3):
    """کلید خصوصی را از محیط می‌خواند و فرمت 0x را نرمال‌سازی می‌کند."""
    raw_key = os.environ.get("PRIVATE_KEY", "").strip()
    if not raw_key:
        raise KeyError("متغیر محیطی PRIVATE_KEY تنظیم نشده است.")
    if not raw_key.startswith("0x"):
        raw_key = "0x" + raw_key
    account = web3.eth.account.from_key(raw_key)
    web3.eth.default_account = account.address
    return account


# --- ۲. جایگزینی داینامیک متغیرها و کامپایل استاندارد ---

def resolve_value(val, context: dict):
    """
    پشتیبانی بازگشتی از متغیرها در آرگومان‌ها (رشته، لیست، دیکشنری):
    - {{ContractName.address}}
    - {{deployer.address}}
    - {{network.chain_id}}
    - {{env.VAR_NAME}}
    - {{wei:0.001}} -> تبدیل خودکار اتر به wei
    """
    if isinstance(val, list):
        return [resolve_value(item, context) for item in val]
    if isinstance(val, dict):
        return {k: resolve_value(v, context) for k, v in val.items()}
    if not isinstance(val, str):
        return val

    # تبدیل مستقیم {{wei:0.01}} به عدد صحیح wei
    wei_match = re.fullmatch(r"\{\{wei:([0-9]+(?:\.[0-9]+)?)\}\}", val.strip())
    if wei_match:
        return Web3.to_wei(wei_match.group(1), "ether")

    pattern = re.compile(r"\{\{([a-zA-Z0-9_]+)\.([a-zA-Z0-9_]+)\}\}")

    # اگر کل رشته دقیقاً یک placeholder باشد، تایپ اصلی حفظ می‌شود (مثلاً int یا str)
    full_match = pattern.fullmatch(val.strip())
    if full_match:
        obj_name, attr_name = full_match.group(1), full_match.group(2)
        if obj_name == "env":
            if attr_name not in os.environ:
                raise KeyError(f"متغیر محیطی '{attr_name}' برای جایگزینی در فرمول پیدا نشد.")
            return os.environ[attr_name]
        if obj_name in context and attr_name in context[obj_name]:
            resolved = context[obj_name][attr_name]
            print(f"🔄 متغیر '{val}' -> '{resolved}'")
            return resolved
        raise KeyError(f"مقدار '{val}' در کانتکست اجرا پیدا نشد.")

    # جایگزینی درون‌رشته‌ای (اگر بخشی از یک متن بزرگ‌تر باشد)
    def _replacer(match):
        obj_name, attr_name = match.group(1), match.group(2)
        if obj_name == "env":
            if attr_name not in os.environ:
                raise KeyError(f"متغیر محیطی '{attr_name}' پیدا نشد.")
            return os.environ[attr_name]
        if obj_name in context and attr_name in context[obj_name]:
            return str(context[obj_name][attr_name])
        raise KeyError(f"مقدار '{{{{{obj_name}.{attr_name}}}}}' در کانتکست پیدا نشد.")

    return pattern.sub(_replacer, val)


def compile_contract_standard(
    source_path: str,
    contract_name: str,
    solc_version: str,
    evm_version: str,
    optimizer_cfg: dict,
    libraries: dict | None = None,
    save_verify_json: bool = True,
) -> tuple[list, str, Path | None]:
    """
    قرارداد را با Standard JSON Input کامپایل می‌کند و همان فایل دقیق را
    برای وریفای در اکسپلوررهای Blockscout/Etherscan ذخیره می‌کند.
    """
    normalized_path = Path(source_path).as_posix()
    if not os.path.exists(normalized_path):
        raise FileNotFoundError(f"فایل قرارداد '{normalized_path}' پیدا نشد.")

    with open(normalized_path, "r", encoding="utf-8") as f:
        source_code = f.read()

    if not solc_version:
        solc_version = detect_solc_version(source_code, DEFAULT_SOLC_VERSION)

    ensure_solc(solc_version)

    standard_input = {
        "language": "Solidity",
        "sources": {
            normalized_path: {
                "content": source_code
            }
        },
        "settings": {
            "optimizer": {
                "enabled": bool(optimizer_cfg.get("enabled", False)),
                "runs": int(optimizer_cfg.get("runs", 200)),
            },
            "evmVersion": evm_version,
            "outputSelection": {
                "*": {
                    "*": [
                        "abi",
                        "evm.bytecode",
                        "evm.deployedBytecode",
                        "evm.methodIdentifiers",
                        "metadata",
                    ]
                }
            },
            "metadata": {
                "useLiteralContent": True
            },
            "libraries": libraries or {},
        },
    }

    print(
        f"📦 کامپایل '{contract_name}' | Solc: {solc_version} | EVM: {evm_version} | "
        f"Optimizer: {standard_input['settings']['optimizer']['enabled']}"
    )

    compiled = solcx.compile_standard(standard_input, allow_paths=".")
    contracts_in_file = compiled.get("contracts", {}).get(normalized_path, {})

    if contract_name not in contracts_in_file:
        available = ", ".join(contracts_in_file.keys())
        raise KeyError(
            f"قرارداد '{contract_name}' در فایل '{normalized_path}' پیدا نشد. قراردادهای موجود: {available}"
        )

    contract_data = contracts_in_file[contract_name]
    abi = contract_data["abi"]
    bytecode = contract_data["evm"]["bytecode"]["object"]
    if not bytecode:
        raise ValueError(f"بایت‌کد '{contract_name}' خالی است (احتمالاً abstract یا interface است).")

    verify_path = None
    if save_verify_json:
        output_dir = Path("verify-explorer-output")
        output_dir.mkdir(parents=True, exist_ok=True)
        verify_path = output_dir / f"{contract_name}-standard-input.json"
        with open(verify_path, "w", encoding="utf-8") as f:
            json.dump(standard_input, f, indent=2, ensure_ascii=False)
        print(f"📝 فایل Standard JSON برای وریفای ذخیره شد: {verify_path}")

    return abi, bytecode, verify_path


# --- ۳. محاسبه داینامیک کارمزد، گس و ارسال تراکنش ایمن ---

def build_fee_options(web3: Web3, supports_eip1559: bool, network_config: dict, attempt: int) -> dict:
    """تنظیمات کارمزد را بر اساس نوع شبکه و شماره تلاش محاسبه می‌کند."""
    retry_boost = 1.0 + (0.20 * attempt)

    if supports_eip1559:
        latest_block = web3.eth.get_block("latest")
        base_fee = int(latest_block["baseFeePerGas"])
        multiplier = float(network_config.get("fee_multiplier", DEFAULT_FEE_MULTIPLIER)) * retry_boost

        configured_priority_gwei = network_config.get("max_priority_fee_gwei")
        if configured_priority_gwei is not None:
            priority_fee = Web3.to_wei(configured_priority_gwei, "gwei")
        else:
            try:
                rpc_priority = int(web3.eth.max_priority_fee)
                cap = Web3.to_wei(DEFAULT_PRIORITY_FEE_GWEI, "gwei")
                priority_fee = min(rpc_priority, cap) if rpc_priority > 0 else Web3.to_wei(0.1, "gwei")
            except Exception:
                priority_fee = Web3.to_wei(DEFAULT_PRIORITY_FEE_GWEI, "gwei")

        priority_fee = int(priority_fee * retry_boost)
        max_fee = int(base_fee * multiplier) + priority_fee

        # اطمینان از بزرگ‌تر یا مساوی بودن maxFee نسبت به priorityFee
        if max_fee < priority_fee:
            max_fee = priority_fee

        print(
            f"💰 EIP-1559 | baseFee={Web3.from_wei(base_fee, 'gwei'):.4f} Gwei | "
            f"maxPriority={Web3.from_wei(priority_fee, 'gwei'):.4f} Gwei | "
            f"maxFee={Web3.from_wei(max_fee, 'gwei'):.4f} Gwei"
        )
        return {
            "maxFeePerGas": max_fee,
            "maxPriorityFeePerGas": priority_fee,
        }

    base_gas_price = int(web3.eth.gas_price)
    gas_price = int(base_gas_price * 1.20 * retry_boost)
    print(f"💰 Legacy | gasPrice={Web3.from_wei(gas_price, 'gwei'):.4f} Gwei")
    return {"gasPrice": gas_price}


def resolve_tx_value(step: dict, context: dict) -> int:
    """مقدار بومی ارسالی همراه تراکنش (در صورت payable بودن) را استخراج می‌کند."""
    if "value" in step:
        return int(resolve_value(step["value"], context))
    if "value_ether" in step:
        eth_val = resolve_value(step["value_ether"], context)
        return Web3.to_wei(str(eth_val), "ether")
    return 0


def apply_gas_limit(web3: Web3, tx_builder, tx_options: dict, step: dict, network_config: dict) -> dict:
    """گس را برای هر دو عملیات deploy و call_function به صورت هوشمند تخمین و کنترل می‌کند."""
    latest_block = web3.eth.get_block("latest")
    block_gas_limit = int(latest_block.get("gasLimit", 30_000_000))

    if "gasLimit" in step and step["gasLimit"] is not None:
        manual_gas = int(step["gasLimit"])
        safe_cap = int(block_gas_limit * 0.95)
        if manual_gas > block_gas_limit:
            print(
                f"⚠️ هشدار: gasLimit دستی ({manual_gas}) از سقف بلاک شبکه ({block_gas_limit}) بیشتر است! "
                f"به {safe_cap} کاهش داده شد."
            )
            manual_gas = safe_cap
        tx_options["gas"] = manual_gas
        print(f"⛽ گس دستی: {manual_gas}")
        return tx_options

    gas_buffer = float(step.get("gas_buffer", network_config.get("gas_buffer", DEFAULT_GAS_BUFFER)))
    estimated = int(tx_builder.estimate_gas({
        "from": tx_options["from"],
        "value": tx_options.get("value", 0),
    }))
    buffered = min(int(estimated * gas_buffer), int(block_gas_limit * 0.95))
    tx_options["gas"] = buffered
    print(f"⛽ گس تخمینی: {estimated} -> با ضریب اطمینان: {buffered}")
    return tx_options


def wait_for_confirmations(web3: Web3, tx_hash, confirmations: int, timeout: int):
    """منتظر receipt می‌ماند، وضعیت موفق (status == 1) را چک می‌کند و کانفرمیشن اضافه می‌گیرد."""
    receipt = web3.eth.wait_for_transaction_receipt(tx_hash, timeout=timeout)
    if receipt.status != 1:
        raise RuntimeError(f"تراکنش در زنجیره ناموفق بود (Reverted). TxHash: {tx_hash.hex()}")

    if confirmations > 1:
        target_block = receipt.blockNumber + confirmations - 1
        print(f"🔒 در انتظار {confirmations} تایید بلاک (بلاک هدف: {target_block})...")
        start = time.time()
        while web3.eth.block_number < target_block:
            if time.time() - start > timeout:
                raise TimeoutError(f"تایم‌اوت در انتظار {confirmations} کانفرمیشن برای {tx_hash.hex()}")
            time.sleep(2)
    return receipt


def send_and_confirm(
    web3: Web3,
    account,
    tx_builder,
    step: dict,
    supports_eip1559: bool,
    network_config: dict,
    next_expected_nonce: int | None,
    dry_run: bool = False,
):
    """ساخت، تخمین هزینه، ارسال و تایید تراکنش با Retry هوشمند."""
    chain_id = int(network_config["chain_id"])
    timeout = int(network_config.get("tx_timeout", DEFAULT_TX_TIMEOUT))
    confirmations = int(step.get("confirmations", network_config.get("confirmations", 1)))
    max_retries = int(network_config.get("max_retries", 4))

    rpc_nonce = web3.eth.get_transaction_count(account.address, "pending")
    current_nonce = max(rpc_nonce, next_expected_nonce) if next_expected_nonce is not None else rpc_nonce
    print(f"⛓️ Nonce انتخاب‌شده: {current_nonce} (RPC pending: {rpc_nonce})")

    for attempt in range(max_retries):
        try:
            fee_opts = build_fee_options(web3, supports_eip1559, network_config, attempt)
            tx_options = {
                "from": account.address,
                "nonce": current_nonce,
                "chainId": chain_id,
                **fee_opts,
            }
            if step.get("_tx_value", 0) > 0:
                tx_options["value"] = step["_tx_value"]

            tx_options = apply_gas_limit(web3, tx_builder, tx_options, step, network_config)

            # بررسی موجودی قبل از ارسال
            price_per_gas = tx_options.get("maxFeePerGas") or tx_options.get("gasPrice")
            max_cost = tx_options["gas"] * price_per_gas + tx_options.get("value", 0)
            balance = web3.eth.get_balance(account.address)
            if balance < max_cost:
                raise RuntimeError(
                    f"موجودی کافی نیست! نیاز حداکثری: {Web3.from_wei(max_cost, 'ether'):.6f} | "
                    f"موجودی فعلی: {Web3.from_wei(balance, 'ether'):.6f}"
                )

            if dry_run:
                print("🧪 [DRY-RUN] شبیه‌سازی موفق بود؛ تراکنشی امضا و ارسال نشد.")
                return None, current_nonce + 1

            tx_data = tx_builder.build_transaction(tx_options)
            signed_tx = web3.eth.account.sign_transaction(tx_data, private_key=account.key)
            raw_tx = getattr(signed_tx, "raw_transaction", None) or getattr(signed_tx, "rawTransaction", None)

            tx_hash = web3.eth.send_raw_transaction(raw_tx)
            print(f"⏳ ارسال شد (Nonce {current_nonce}) | Hash: {tx_hash.hex()}")

            receipt = wait_for_confirmations(web3, tx_hash, confirmations, timeout)
            return receipt, current_nonce + 1

        except (Web3RPCError, ValueError) as e:
            msg = str(e).lower()
            is_nonce_issue = "nonce too low" in msg or "already known" in msg
            is_fee_issue = "replacement transaction underpriced" in msg or "max fee per gas less than block base fee" in msg
            is_rate_or_net = "429" in msg or "timeout" in msg or "too many requests" in msg

            if attempt < max_retries - 1 and (is_nonce_issue or is_fee_issue or is_rate_or_net):
                if is_nonce_issue:
                    rpc_nonce = web3.eth.get_transaction_count(account.address, "pending")
                    current_nonce = max(current_nonce + 1, rpc_nonce)
                    print(f"⚠️ خطای Nonce؛ تلاش مجدد با Nonce={current_nonce}...")
                elif is_fee_issue:
                    print("⚠️ کارمزد پایین بود؛ افزایش کارمزد و تلاش مجدد...")
                else:
                    print("⚠️ محدودیت نرخ RPC یا تایم‌اوت؛ صبر و تلاش مجدد...")
                time.sleep(3 * (attempt + 1))
                continue
            raise

    raise RuntimeError("تراکنش پس از حداکثر تعداد تلاش ناموفق ماند.")


# --- ۴. موتور اجرای فرمول ---

def save_deployment_report(
    formula_path: str,
    formula: dict,
    network_config: dict,
    account_address: str,
    records: list[dict],
):
    """گزارش کامل دیپلوی (آدرس‌ها، هش تراکنش‌ها و ABIها) را ذخیره می‌کند."""
    net_id = network_config["id"]
    out_dir = Path("deployments") / net_id
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(formula_path).stem
    report_path = out_dir / f"{stem}-latest.json"

    payload = {
        "formula": formula.get("name", stem),
        "network_id": net_id,
        "chain_id": int(network_config["chain_id"]),
        "explorer_url": network_config.get("explorer_url", ""),
        "deployer": account_address,
        "deployed_at_utc": datetime.now(timezone.utc).isoformat(),
        "steps": records,
    }
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    print(f"📄 گزارش نهایی استقرار ذخیره شد: {report_path}")


def execute_formula(
    web3: Web3,
    account,
    formula_path: str,
    supports_eip1559: bool,
    network_config: dict,
    dry_run: bool = False,
    save_verify_json: bool = True,
    cli_solc_version: str | None = None,
):
    if not os.path.exists(formula_path):
        raise FileNotFoundError(f"فایل فرمول '{formula_path}' پیدا نشد.")

    with open(formula_path, "r", encoding="utf-8") as f:
        formula = json.load(f)

    print(f"\n🚀 شروع اجرای دستورالعمل: {formula.get('name', formula_path)}")
    balance_eth = Web3.from_wei(web3.eth.get_balance(account.address), "ether")
    print(f"👤 دیپلویر: {account.address} | موجودی: {balance_eth:.6f}")

    context = {
        "deployer": {"address": account.address},
        "network": {"chain_id": int(network_config["chain_id"]), "id": network_config["id"]},
    }
    records = []
    next_expected_nonce = None
    step_delay = float(formula.get("step_delay", network_config.get("step_delay", DEFAULT_STEP_DELAY)))
    explorer_base = network_config.get("explorer_url", "").rstrip("/")

    for step in sorted(formula["steps"], key=lambda s: s["step"]):
        step_num = step["step"]
        action = step["action"]
        contract_name = step["contractName"]
        alias = step.get("save_as", contract_name)

        print(f"\n--- مرحله {step_num}: '{action}' برای '{contract_name}' (کلید: {alias}) ---")
        if step_num > 1 and step_delay > 0 and not dry_run:
            time.sleep(step_delay)

        step_copy = dict(step)
        step_copy["_tx_value"] = resolve_tx_value(step_copy, context)

        if action == "deploy":
            source_path = step["source"]
            solc_ver = cli_solc_version or step.get("solc_version") or formula.get("solc_version")
            evm_ver = step.get("evm_version") or formula.get("evm_version") or network_config.get("evm_version", DEFAULT_EVM_VERSION)
            optimizer_cfg = step.get("optimizer") or formula.get("optimizer") or DEFAULT_OPTIMIZER
            libraries = resolve_value(step.get("libraries", {}), context)

            abi, bytecode, verify_path = compile_contract_standard(
                source_path=source_path,
                contract_name=contract_name,
                solc_version=solc_ver,
                evm_version=evm_ver,
                optimizer_cfg=optimizer_cfg,
                libraries=libraries,
                save_verify_json=save_verify_json,
            )

            constructor_args = resolve_value(step.get("args", []), context)
            Contract = web3.eth.contract(abi=abi, bytecode=bytecode)
            tx_builder = Contract.constructor(*constructor_args)

            receipt, next_expected_nonce = send_and_confirm(
                web3, account, tx_builder, step_copy, supports_eip1559, network_config, next_expected_nonce, dry_run
            )

            if dry_run:
                dummy_addr = "0x0000000000000000000000000000000000000000"
                context[alias] = {"address": dummy_addr, "abi": abi}
                continue

            contract_address = receipt.contractAddress
            context[alias] = {
                "address": contract_address,
                "abi": abi,
                "tx_hash": receipt.transactionHash.hex(),
            }
            print(f"✅ '{contract_name}' دیپلوی شد: {contract_address}")
            if explorer_base:
                print(f"🔎 اکسپلورر: {explorer_base}/address/{contract_address}")

            records.append({
                "step": step_num,
                "action": action,
                "contractName": contract_name,
                "alias": alias,
                "address": contract_address,
                "tx_hash": receipt.transactionHash.hex(),
                "block_number": receipt.blockNumber,
                "gas_used": receipt.gasUsed,
                "verify_json": str(verify_path) if verify_path else None,
            })

        elif action == "call_function":
            if alias not in context:
                raise KeyError(f"قرارداد '{alias}' هنوز در کانتکست وجود ندارد (ابتدا باید دیپلوی شود یا آدرسش ثبت شود).")

            target_info = context[alias]
            if dry_run and target_info["address"] == "0x0000000000000000000000000000000000000000":
                print(f"🧪 [DRY-RUN] فراخوانی '{step['function']}' روی '{alias}' در حالت شبیه‌سازی رد شد.")
                continue

            function_name = step["function"]
            function_args = resolve_value(step.get("args", []), context)
            contract_instance = web3.eth.contract(address=target_info["address"], abi=target_info["abi"])
            func = getattr(contract_instance.functions, function_name)
            tx_builder = func(*function_args)

            receipt, next_expected_nonce = send_and_confirm(
                web3, account, tx_builder, step_copy, supports_eip1559, network_config, next_expected_nonce, dry_run
            )

            if not dry_run:
                print(f"✅ تابع '{function_name}' روی '{alias}' اجرا شد | Tx: {receipt.transactionHash.hex()}")
                records.append({
                    "step": step_num,
                    "action": action,
                    "contractName": contract_name,
                    "alias": alias,
                    "function": function_name,
                    "tx_hash": receipt.transactionHash.hex(),
                    "block_number": receipt.blockNumber,
                    "gas_used": receipt.gasUsed,
                })

        else:
            raise ValueError(f"اکشن ناشناخته در مرحله {step_num}: '{action}'")

    if not dry_run:
        save_deployment_report(formula_path, formula, network_config, account.address, records)

    print(f"\n🎉 اجرای دستورالعمل '{formula.get('name', formula_path)}' با موفقیت به پایان رسید.")


# --- ۵. نقطه ورود CLI ---

def parse_args():
    parser = argparse.ArgumentParser(description="Dynamic Multi-Chain Formula Smart Contract Deployer")
    parser.add_argument("formula", help="نام فایل فرمول داخل پوشه formulas یا مسیر کامل فایل JSON")
    parser.add_argument("network_id", help="شناسه شبکه (id) مطابق networks.json")
    parser.add_argument("--dry-run", action="store_true", help="تست کامپایل و تخمین گس بدون ارسال تراکنش")
    parser.add_argument("--no-verify-json", action="store_true", help="عدم تولید فایل Standard JSON در verify-explorer-output")
    parser.add_argument("--solc-version", default=None, help="نسخه دستی کامپایلر Solc (مثلاً 0.8.24)")
    return parser.parse_args()


def main():
    args = parse_args()
    formula_path = args.formula if os.path.exists(args.formula) else os.path.join("formulas", args.formula)

    try:
        network_config = load_network_config(args.network_id)
        web3, supports_eip1559 = connect_web3(network_config)
        account = load_account(web3)
        execute_formula(
            web3=web3,
            account=account,
            formula_path=formula_path,
            supports_eip1559=supports_eip1559,
            network_config=network_config,
            dry_run=args.dry_run,
            save_verify_json=not args.no_verify_json,
            cli_solc_version=args.solc_version,
        )
    except Exception as e:
        print(f"\n❌ خطای بحرانی: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
