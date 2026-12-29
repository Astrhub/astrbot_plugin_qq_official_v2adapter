class HandlerList(list):
    def get_handler_by_full_name(self, name):
        for handler in self:
            if handler.handler_full_name == name:
                return handler
        return None
