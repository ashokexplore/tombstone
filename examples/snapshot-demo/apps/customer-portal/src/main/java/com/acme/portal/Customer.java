package com.acme.portal;

import jakarta.persistence.*;

@Entity
@Table(name = "customers", schema = "app")
public class Customer {
    @Id Long id;
    String email;
    String name;
}
