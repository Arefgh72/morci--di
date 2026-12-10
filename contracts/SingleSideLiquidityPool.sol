// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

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

/**
 * @title SingleSideLiquidityPool
 * @dev Holds ONLY native network coin (no pair token reserve).
 * Prices PSYEr dynamically via: Reserve * Amount / (CirculatingSupply + VirtualSupply)
 * Controlled exclusively by LuckyPullProxy.
 */
contract SingleSideLiquidityPool is Context, Ownable {
    uint256 public constant BPS_DENOMINATOR = 10_000;
    uint256 public constant MAX_SELL_FEE_BPS = 2_000; // Max 20% spread protection

    uint256 public virtualSupply;
    uint256 public sellFeeBps;

    uint256 public totalInjectedNative;
    uint256 public totalPullFundedNative;
    uint256 public totalPaidOutNative;

    event NativeDeposited(address indexed from, uint256 amount, bool isInjection, uint256 newPoolBalance);
    event SellerPaid(address indexed recipient, uint256 burnedTokens, uint256 nativePaid, uint256 remainingPoolBalance);
    event PoolWithdrawn(address indexed to, uint256 amount);
    event PoolConfigUpdated(uint256 newVirtualSupply, uint256 newSellFeeBps);

    constructor(
        address initialOwner,
        uint256 _virtualSupply,
        uint256 _sellFeeBps
    ) Ownable(initialOwner) {
        require(_sellFeeBps <= MAX_SELL_FEE_BPS, "Pool: Fee exceeds max");
        virtualSupply = _virtualSupply;
        sellFeeBps = _sellFeeBps;
    }

    receive() external payable {
        revert("Pool: Direct transfers disabled; use LuckyPullProxy");
    }

    fallback() external payable {
        revert("Pool: Direct calls disabled; use LuckyPullProxy");
    }

    function getPoolBalance() public view returns (uint256) {
        return address(this).balance;
    }

    /**
     * @notice Quotes native payout for selling `tokenAmount` given `totalTokenSupply` before burn.
     */
    function quoteSell(uint256 tokenAmount, uint256 totalTokenSupply) public view returns (uint256 payout) {
        uint256 reserve = address(this).balance;
        if (reserve == 0 || tokenAmount == 0 || totalTokenSupply == 0 || tokenAmount > totalTokenSupply) {
            return 0;
        }
        uint256 effectiveSupply = totalTokenSupply + virtualSupply;
        uint256 gross = (reserve * tokenAmount) / effectiveSupply;
        payout = (gross * (BPS_DENOMINATOR - sellFeeBps)) / BPS_DENOMINATOR;
    }

    /**
     * @notice Returns estimated native price (in wei) for 1 full PSYEr token (1e18).
     */
    function getTokenPriceWei(uint256 totalTokenSupply) external view returns (uint256) {
        uint256 reserve = address(this).balance;
        uint256 effectiveSupply = totalTokenSupply + virtualSupply;
        if (reserve == 0 || effectiveSupply == 0) {
            return 0;
        }
        uint256 gross = (reserve * 1e18) / effectiveSupply;
        return (gross * (BPS_DENOMINATOR - sellFeeBps)) / BPS_DENOMINATOR;
    }

    function depositNative(address from, bool isInjection) external payable onlyOwner {
        require(msg.value > 0, "Pool: Cannot deposit 0");
        if (isInjection) {
            totalInjectedNative += msg.value;
        } else {
            totalPullFundedNative += msg.value;
        }
        emit NativeDeposited(from, msg.value, isInjection, address(this).balance);
    }

    function paySeller(
        address payable recipient,
        uint256 tokenAmount,
        uint256 totalSupplyBeforeBurn
    ) external onlyOwner returns (uint256 payout) {
        require(recipient != address(0), "Pool: Zero recipient");
        payout = quoteSell(tokenAmount, totalSupplyBeforeBurn);
        require(payout > 0, "Pool: Payout is zero");

        totalPaidOutNative += payout;
        (bool sent, ) = recipient.call{value: payout}("");
        require(sent, "Pool: Native transfer failed");

        emit SellerPaid(recipient, tokenAmount, payout, address(this).balance);
    }

    function withdrawAll(address payable to) external onlyOwner returns (uint256 amount) {
        require(to != address(0), "Pool: Zero recipient");
        amount = address(this).balance;
        require(amount > 0, "Pool: Pool is empty");

        (bool sent, ) = to.call{value: amount}("");
        require(sent, "Pool: Withdraw failed");

        emit PoolWithdrawn(to, amount);
    }

    function setConfig(uint256 _virtualSupply, uint256 _sellFeeBps) external onlyOwner {
        require(_sellFeeBps <= MAX_SELL_FEE_BPS, "Pool: Fee exceeds max");
        virtualSupply = _virtualSupply;
        sellFeeBps = _sellFeeBps;
        emit PoolConfigUpdated(_virtualSupply, _sellFeeBps);
    }
}
