package com.acme.portal;

import org.springframework.data.jpa.repository.*;
import java.util.List;

public interface OrderRepository extends JpaRepository<Order, Long> {
    @Query(value = "SELECT o.* FROM app.orders o JOIN app.order_items i ON i.order_id = o.id WHERE o.customer_id = :cid", nativeQuery = true)
    List<Order> findWithItems(Long cid);

    @Query(value = "SELECT o.* FROM app.orders o WHERE o.created_at > now() - interval '30 days'", nativeQuery = true)
    List<Order> recent();
}
