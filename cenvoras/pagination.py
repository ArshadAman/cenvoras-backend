from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response


class StandardResultsSetPagination(PageNumberPagination):
    """
    Global pagination class for Cenvoras.
    Returns 15 items per page by default.
    Clients can override with ?page_size=N (up to 1000).
    """
    page_size = 15
    page_size_query_param = 'page_size'
    max_page_size = 1000

    def get_page_size(self, request):
        if self.page_size_query_param:
            raw = request.query_params.get(self.page_size_query_param) or request.query_params.get('limit')
            if raw is not None:
                try:
                    size = int(raw)
                    if size > 0:
                        return min(size, self.max_page_size)
                except (ValueError, TypeError):
                    pass
        return self.page_size

    def get_paginated_response(self, data):
        return Response({
            'count': self.page.paginator.count,
            'next': self.get_next_link(),
            'previous': self.get_previous_link(),
            'total_pages': self.page.paginator.num_pages,
            'current_page': self.page.number,
            'results': data,
        })
