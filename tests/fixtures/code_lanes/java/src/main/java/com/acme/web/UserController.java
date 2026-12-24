package com.acme.web;

import java.util.List;
import org.springframework.web.bind.annotation.*;

@RestController
@RequestMapping("/api/users")
public class UserController {
    static final String BY_ID = "/{id:[0-9]+}";

    @GetMapping
    public List<String> listUsers() { return List.of(); }

    @GetMapping(BY_ID)
    public String userById(@PathVariable long id) { return "user " + id; }

    @RequestMapping(value = {"/{id}/disable", "/{id}/off"},
                    method = {RequestMethod.POST, RequestMethod.PUT})
    public void disableUser(@PathVariable long id) { if (id <= 0) throw new IllegalArgumentException(); }

    @PostMapping("${admin.prefix}/reset")
    public void resetUsers() {}
}
