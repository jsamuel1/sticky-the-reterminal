### firmware: a failed panel bring-up frees what it had taken

If the CO5300 or ST7796 panel fails part-way through init, it now releases the panel, IO, semaphore and SPI bus instead of leaking them.
