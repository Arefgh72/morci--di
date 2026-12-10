// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

interface IPSYErToken {
    function mint(address to, uint256 amount) external;
    function burnFrom(address account, uint256 amount) external;
    function balanceOf(address account) external view returns (uint256);
    function totalSupply() external view returns (uint256);
}

interface IFASOPNFT {
    function mint(address to) external returns (uint256);
    function balanceOf(address owner_) external view returns (uint256);
    function totalSupply() external view returns (uint256);
    function setBaseURI(string calldata newBaseURI) external;
}

interface ISingleSidePool {
    function depositNative(address from, bool isInjection) external payable;
    function paySeller(address payable recipient, uint256 tokenAmount, uint256 totalSupplyBeforeBurn) external returns (uint256);
    function withdrawAll(address payable to) external returns (uint256);
    function setConfig(uint256 _virtualSupply, uint256 _sellFeeBps) external;
    function getPoolBalance() external view returns (uint256);
    function quoteSell(uint256 tokenAmount, uint256 totalTokenSupply) external view returns (uint256);
    function getTokenPriceWei(uint256 totalTokenSupply) external view returns (uint256);
    function virtualSupply() external view returns (uint256);
    function sellFeeBps() external view returns (uint256);
}

abstract contract Context {
    function _msgSender() internal view virtual returns (address) {
        return msg.sender;
    }
}

abstract contract Ownable is Context {
    address private _owner;

    event OwnershipTransferred(address indexed previousOwner, address indexed newOwner);

    constructor(address initialOwner) {
        require(initialOwner != address(0), "Ownable: zero initial owner");
        _transferOwnership(initialOwner);
    }

    function owner() public view virtual returns (address) {
        return _owner;
    }

    modifier onlyOwner() {
        require(owner() == _msgSender(), "Ownable: caller is not the owner");
        _;
    }

    function transferOwnership(address newOwner) public virtual onlyOwner {
        require(newOwner != address(0), "Ownable: new owner is zero address");
        _transferOwnership(newOwner);
    }

    function _transferOwnership(address newOwner) internal virtual {
        address oldOwner = _owner;
        _owner = newOwner;
        emit OwnershipTransferred(oldOwner, newOwner);
    }
}

abstract contract ReentrancyGuard {
    uint256 private constant _NOT_ENTERED = 1;
    uint256 private constant _ENTERED = 2;
    uint256 private _status = _NOT_ENTERED;

    modifier nonReentrant() {
        require(_status != _ENTERED, "ReentrancyGuard: reentrant call");
        _status = _ENTERED;
        _;
        _status = _NOT_ENTERED;
    }
}

/**
 * @title LuckyPullProxy
 * @notice Single public entry point for pulling luck, minting FASOP, earning PSYEr,
 * single-sided native liquidity injection, burning PSYEr to sell, and owner pool withdrawal.
 */
contract LuckyPullProxy is Context, Ownable, ReentrancyGuard {
    IPSYErToken public immutable psyToken;
    IFASOPNFT public immutable fasopNft;
    ISingleSidePool public immutable liquidityPool;

    uint256 public constant MIN_PULL_FEE = 0.001 ether;
    uint256 public constant MAX_PULL_FEE = 1 ether;
    uint256 public constant MIN_REWARD = 1 ether;
    uint256 public constant MAX_REWARD = 10_000 ether;

    uint256 public constant MAX_NFT_BONUS_COUNT = 20;
    uint256 public constant BONUS_PER_NFT_BPS = 500; // +5% per FASOP NFT, capped at +100%

    uint256 public pullNonce;
    bytes32 private _entropySeed;

    event LuckPulled(
        address indexed user,
        uint256 nativePaid,
        uint256 nftCountBefore,
        uint256 indexed mintedNftId,
        uint256 psyReward
    );
    event TokensSold(address indexed user, uint256 psyBurned, uint256 nativeReceived);
    event LiquidityInjected(address indexed provider, uint256 nativeAmount);
    event PoolFullWithdrawn(address indexed owner, uint256 amount);

    constructor(
        address _psyToken,
        address _fasopNft,
        address _liquidityPool,
        address initialOwner
    ) Ownable(initialOwner) {
        require(_psyToken != address(0), "Proxy: zero PSYEr address");
        require(_fasopNft != address(0), "Proxy: zero FASOP address");
        require(_liquidityPool != address(0), "Proxy: zero Pool address");

        psyToken = IPSYErToken(_psyToken);
        fasopNft = IFASOPNFT(_fasopNft);
        liquidityPool = ISingleSidePool(_liquidityPool);

        _entropySeed = keccak256(
            abi.encodePacked(block.timestamp, block.number, msg.sender, address(this))
        );
    }

    receive() external payable {
        revert("Proxy: Call pullLuck() or injectLiquidity()");
    }

    /**
     * @notice Pay 0.001 to 1 native coin -> 100% enters pool, mints 1 FASOP NFT, and rewards 1 to 10,000 PSYEr.
     */
    function pullLuck() external payable nonReentrant returns (uint256 mintedNftId, uint256 psyReward) {
        require(msg.value >= MIN_PULL_FEE && msg.value <= MAX_PULL_FEE, "Proxy: Value must be 0.001 to 1 native");

        uint256 nftCountBefore = fasopNft.balanceOf(msg.sender);
        psyReward = _computeReward(msg.value, nftCountBefore);

        // 1. Forward 100% of native payment to the single-sided pool
        liquidityPool.depositNative{value: msg.value}(msg.sender, false);

        // 2. Mint 1 FASOP NFT for the user
        mintedNftId = fasopNft.mint(msg.sender);

        // 3. Mint random PSYEr reward (1 to 10,000) for the user
        psyToken.mint(msg.sender, psyReward);

        emit LuckPulled(msg.sender, msg.value, nftCountBefore, mintedNftId, psyReward);
    }

    /**
     * @notice Sells user's PSYEr tokens to the single-sided pool; tokens are burned and native coin is paid out.
     */
    function sellPSYEr(uint256 tokenAmount) external nonReentrant returns (uint256 nativeOut) {
        require(tokenAmount > 0, "Proxy: Amount must be > 0");
        require(psyToken.balanceOf(msg.sender) >= tokenAmount, "Proxy: Insufficient PSYEr balance");

        uint256 supplyBefore = psyToken.totalSupply();
        psyToken.burnFrom(msg.sender, tokenAmount);
        nativeOut = liquidityPool.paySeller(payable(msg.sender), tokenAmount, supplyBefore);

        emit TokensSold(msg.sender, tokenAmount, nativeOut);
    }

    /**
     * @notice Single-sided native liquidity injection directly into the pool (no PSYEr pair needed).
     */
    function injectLiquidity() external payable nonReentrant {
        require(msg.value > 0, "Proxy: Cannot inject 0");
        liquidityPool.depositNative{value: msg.value}(msg.sender, true);
        emit LiquidityInjected(msg.sender, msg.value);
    }

    // --- Admin Only Functions (Only Proxy Owner) ---

    /**
     * @notice Special withdraw button: ONLY Proxy Owner can withdraw the entire pool balance.
     */
    function withdrawPoolAll() external onlyOwner nonReentrant returns (uint256 withdrawnAmount) {
        withdrawnAmount = liquidityPool.withdrawAll(payable(owner()));
        emit PoolFullWithdrawn(owner(), withdrawnAmount);
    }

    function setPoolConfig(uint256 _virtualSupply, uint256 _sellFeeBps) external onlyOwner {
        liquidityPool.setConfig(_virtualSupply, _sellFeeBps);
    }

    function setNftBaseURI(string calldata _baseURI) external onlyOwner {
        fasopNft.setBaseURI(_baseURI);
    }

    // --- View Helpers ---

    function previewSell(uint256 tokenAmount) external view returns (uint256) {
        return liquidityPool.quoteSell(tokenAmount, psyToken.totalSupply());
    }

    function getPoolStats()
        external
        view
        returns (
            uint256 poolNativeBalance,
            uint256 psyTotalSupply,
            uint256 fasopTotalSupply,
            uint256 tokenPriceWei,
            uint256 virtualSupply,
            uint256 sellFeeBps
        )
    {
        psyTotalSupply = psyToken.totalSupply();
        poolNativeBalance = liquidityPool.getPoolBalance();
        fasopTotalSupply = fasopNft.totalSupply();
        tokenPriceWei = liquidityPool.getTokenPriceWei(psyTotalSupply);
        virtualSupply = liquidityPool.virtualSupply();
        sellFeeBps = liquidityPool.sellFeeBps();
    }

    function getUserStats(address user)
        external
        view
        returns (
            uint256 psyBalance,
            uint256 fasopBalance,
            uint256 nftBonusBps
        )
    {
        psyBalance = psyToken.balanceOf(user);
        fasopBalance = fasopNft.balanceOf(user);
        uint256 capped = fasopBalance > MAX_NFT_BONUS_COUNT ? MAX_NFT_BONUS_COUNT : fasopBalance;
        nftBonusBps = 10_000 + (capped * BONUS_PER_NFT_BPS);
    }

    // --- Internal Reward Engine (No PREVRANDAO for QMS Compatibility) ---

    function _computeReward(uint256 nativePaid, uint256 nftCount) internal returns (uint256) {
        pullNonce++;
        bytes32 prevHash = block.number > 0 ? blockhash(block.number - 1) : bytes32(0);

        _entropySeed = keccak256(
            abi.encodePacked(
                _entropySeed,
                prevHash,
                block.timestamp,
                block.number,
                msg.sender,
                nativePaid,
                nftCount,
                pullNonce
            )
        );

        uint256 roll = uint256(_entropySeed) % 10_000;
        uint256 subRoll = (uint256(_entropySeed) >> 16) % 1_000;

        // 1. Payment base: maps [0.001 .. 1 ether] -> [10 .. 5,000 PSYEr]
        uint256 payNorm = ((nativePaid - MIN_PULL_FEE) * 10_000) / (MAX_PULL_FEE - MIN_PULL_FEE);
        uint256 payBaseWei = 10 ether + ((payNorm * 4_990 ether) / 10_000);

        // 2. NFT multiplier: 1.0x (0 NFTs) up to 2.0x (20+ FASOP NFTs)
        uint256 cappedNfts = nftCount > MAX_NFT_BONUS_COUNT ? MAX_NFT_BONUS_COUNT : nftCount;
        uint256 nftMultBps = 10_000 + (cappedNfts * BONUS_PER_NFT_BPS);

        // 3. Random luck tier multiplier: [0.10x .. 2.00x]
        uint256 luckBps;
        if (roll < 6_000) {
            // 60% Common: 0.10x - 0.60x
            luckBps = 1_000 + ((subRoll * 5_000) / 1_000);
        } else if (roll < 8_800) {
            // 28% Rare: 0.60x - 1.00x
            luckBps = 6_000 + ((subRoll * 4_000) / 1_000);
        } else if (roll < 9_800) {
            // 10% Epic: 1.00x - 1.50x
            luckBps = 10_000 + ((subRoll * 5_000) / 1_000);
        } else {
            // 2% Jackpot: 2.00x
            luckBps = 20_000;
        }

        uint256 reward = (((payBaseWei * nftMultBps) / 10_000) * luckBps) / 10_000;
        if (reward < MIN_REWARD) return MIN_REWARD;
        if (reward > MAX_REWARD) return MAX_REWARD;
        return reward;
    }
}
