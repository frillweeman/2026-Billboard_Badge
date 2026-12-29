import machine
import micropython
import time
import asyncio as aio
import lvgl

# A display left over from before a soft reset points into the wiped heap
if lvgl.display_get_default() is not None:
    machine.reset()

try:
    time.sleep(0.5)
    print("Importing libraries...")
    from lib.app_switcher import switcher
    from lib.button import scan as button_scan, UserA, UserB
    from lib.epd import display
    from lib.led_bar import leds
    print("Importing apps...")
except Exception as ex:
    # If anything goes wrong at import time, wait a second and print it
    # Sometimes these are hard to see, so the delay and extra print may help
    import sys
    import time

    time.sleep(1)
    sys.print_exception(ex)
    raise


async def main():
    try:  # opt-in BLE presence advert; off (and BLE untouched) unless enabled
        from lib import presence
        presence.start()
        aio.create_task(presence.keep_alive())
    except Exception as ex:
        print("presence:", ex)

    print("Initializing main...")

    _button_task = aio.create_task(button_scan())
    _display_task = aio.create_task(display.run())
    _led_task = aio.create_task(leds.update())
    _apps_task = aio.create_task(switcher.arun())

    print("Running main loop...")
    while True:
        print("Main 60s heartbeat --^v--^v--")
        micropython.mem_info()
        await aio.sleep(60)


if __name__ == "__main__":


    try:
        aio.run(main())
    finally:
        # Must happen before the heap is wiped. deinit alone crashes.
        _disp = lvgl.display_get_default()
        if _disp:
            _disp.delete()
        lvgl.deinit()
