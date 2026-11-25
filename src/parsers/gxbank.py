import logging

logger = logging.getLogger("banksync.parsers.gxbank")


def parse_gxbank(pdf, label="GXBank"):
    logger.info("Parsing %s (not yet implemented)", label)
    return []