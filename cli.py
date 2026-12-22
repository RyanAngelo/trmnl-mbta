#!/usr/bin/env python3
"""
TRMNL MBTA Schedule Display - Command Line Application
Fetches MBTA predictions and updates TRMNL display without web server overhead.
"""

import asyncio
import logging
import sys
from datetime import datetime
from pathlib import Path

# Add the src directory to the Python path
src_path = str(Path(__file__).parent / "src")
if src_path not in sys.path:
    sys.path.insert(0, src_path)

from mbta.api import fetch_predictions
from mbta.commute import build_commute
from mbta.config import safe_load_config
from mbta.display import process_predictions, update_trmnl_display, send_to_trmnl, get_rate_limit_status
from mbta.models import Prediction

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Touched after each successful cycle; the Docker health check watches its age
HEARTBEAT_FILE = Path("/tmp/trmnl-mbta-heartbeat")

# Global variable to track prediction changes
_last_prediction_hash = None

# Content of the last commute display delivered
_last_commute = None

def calculate_prediction_hash(predictions: list[Prediction]) -> int:
    """Calculate a hash of predictions for change detection."""
    # Convert None values to empty strings for sorting to avoid comparison errors
    prediction_tuples = sorted([
        (pred.route_id, pred.stop_id, pred.departure_time or "", pred.arrival_time or "", pred.direction_id)
        for pred in predictions
    ])
    return hash(str(prediction_tuples))

async def run_once() -> bool:
    """Run one update cycle. Returns False if an update was needed but not delivered."""
    global _last_prediction_hash
    
    success = True
    if not get_rate_limit_status()["can_update"]:
        logger.info("Waiting for the next TRMNL update slot")
        return False

    try:
        config = safe_load_config()
        if config.views:
            return await run_commute(config)
        predictions = await fetch_predictions(config.route_id)
        print(f"Got {len(predictions)} predictions for {config.route_id} line")
        
        # Check if predictions have changed using hash comparison
        prediction_hash = calculate_prediction_hash(predictions)
        
        if prediction_hash != _last_prediction_hash:
            # Only remember these predictions once delivered, so a failed update is retried
            success = await update_display(predictions)
            if success:
                _last_prediction_hash = prediction_hash
                print("✅ Update complete - predictions changed")
            else:
                print("⚠️  Update not sent - will retry (see log)")
        else:
            logger.info("Predictions unchanged, skipping display update")
            print("⏭️  Skipped update - no changes detected")
        
        # Show rate limiting status
        rate_status = get_rate_limit_status()
        print(f"📊 Rate limit: {rate_status['updates_this_hour']}/{rate_status['max_updates_per_hour']} updates this hour")
        return success
            
    except Exception as e:
        logger.error(f"Error running once: {str(e)}")
        print(f"❌ Error: {str(e)}")
        return False

async def run_commute(config) -> bool:
    """Update the commute display. Returns False if an update was needed but not delivered."""
    global _last_commute
    variables = await build_commute(config)
    content = {k: v for k, v in variables.items() if k != "u"}
    if content == _last_commute:
        print("⏭️  Skipped update - no changes detected")
        return True
    # Only remember this content once delivered, so a failed update is retried
    if not await send_to_trmnl(variables):
        print("⚠️  Update not sent - will retry (see log)")
        return False
    _last_commute = content
    print(f"✅ Update complete - {variables['s']} toward {variables['to']}")
    return True

async def update_display(predictions: list[Prediction]) -> bool:
    """Process predictions and update the TRMNL display. Returns True if delivered."""
    config = safe_load_config()
    logger.info(f"Current route config: {config.route_id}")

    stop_predictions, stop_names = await process_predictions(
        predictions, config.route_id, config.stops
    )

    return await update_trmnl_display(
        line_name=config.route_id,
        last_updated=datetime.now().strftime("%I:%M %p"),
        stop_predictions=stop_predictions,
        stop_names=stop_names,
    )

async def update_loop(interval: int = 30) -> None:
    """Main update loop."""
    print("🚇 Starting TRMNL MBTA Schedule Display")
    print(f"⏰ Update interval: {interval} seconds")
    print("📊 Rate limiting: Max 12 webhooks per hour (1 every 5 minutes)")
    print("🔄 Press Ctrl+C to stop\n")
    
    while True:
        try:
            if await run_once():
                HEARTBEAT_FILE.touch()
        except Exception as e:
            logger.error(f"Error in update loop: {str(e)}")
            print(f"❌ Error in update loop: {str(e)}")
        
        await asyncio.sleep(interval)

async def main():
    """Main entry point."""
    import argparse
    
    parser = argparse.ArgumentParser(description="TRMNL MBTA Schedule Display")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    parser.add_argument("--interval", type=int, default=30, help="Update interval in seconds (default: 30)")
    parser.add_argument("--route", help="Override route from config")
    args = parser.parse_args()

    # Override route if specified
    if args.route:
        config = safe_load_config()
        if args.route != config.route_id:
            # The chosen stops and views belong to the previous route
            config.stops = []
            config.views = []
        config.route_id = args.route
        from mbta.config import safe_save_config
        safe_save_config(config)
        print(f"🔄 Route updated to: {args.route}")

    if args.once:
        # Run once and exit
        print("🔄 Running once...")
        if not await run_once():
            print("❌ Update failed")
            sys.exit(1)
        print("✅ Done")
    else:
        # Run continuous update loop
        try:
            await update_loop(args.interval)
        except KeyboardInterrupt:
            print("\n🛑 Stopping...")
            print("👋 Goodbye!")

if __name__ == "__main__":
    asyncio.run(main())
