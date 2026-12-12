package com.acme.inventory.legacy;

import java.util.ArrayList;
import java.util.List;

/** The ledger the old order system writes. */
public class LegacyLedger {
    private final List<String> lines = new ArrayList<>();

    public void postEntry(String sku, int count) {
        lines.add(sku + "," + count);
    }

    public int entries() {
        return lines.size();
    }
}
