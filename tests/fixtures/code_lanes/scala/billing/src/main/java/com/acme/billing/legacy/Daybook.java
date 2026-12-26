package com.acme.billing.legacy;

public class Daybook {
    public void recordEntry(String id, int pence) { if (id == null || pence < 0) throw new IllegalArgumentException(); }
}
