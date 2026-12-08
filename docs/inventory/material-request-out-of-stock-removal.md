# Out-of-stock material request lines

An issuer with material request approval permission may remove the outstanding
quantity of an ISSUE line while the request is SUBMITTED, PENDING_STOCK, or
PARTIALLY_ISSUED. The detail page offers Remove only when the line has no stock
left after earlier request lines are allocated from the same item and warehouse.
The service repeats this check under request, line, and inventory-item locks.

Removal retains the line, original requested quantity, issued quantity, saved
serials, and inventory transactions. It records `removed_qty`, `removed_at`,
`removed_by_id`, and `out_of_stock`. The line moves to the detail page's Removed
(out of stock) section. No inventory transaction is posted by removal.

Outstanding quantity is `max(requested_qty - ordered_qty - removed_qty, 0)`.
For ISSUE requests, `ordered_qty` is the historical issued counter. Removing a
line before any stock is issued leaves the request SUBMITTED or PENDING_STOCK.
After at least one unit has been issued, the request is ISSUED when no quantity
remains outstanding; otherwise it is PARTIALLY_ISSUED. An unissued request
cannot become ISSUED by removing its last outstanding line; cancel it instead.

Self-Care receives complete cumulative line outcomes through
`fulfillment_version=2` after any line is removed. Every version 2 line includes
`removed_qty`, including zero. Version 1 remains unchanged for requests without
removed lines. Deploy the accepting Dotmac Sub consumer before the ERP producer
that enables removal. Sub must validate issued plus removed against the original
request and allocate only quantities actually issued.
