from django.contrib import admin
from membership.models import Membership, Contact, Fee, BillingCycle, Bill,\
    Payment, InvoicingDetails


class ContactAdmin(admin.ModelAdmin):
    search_fields = [
        'first_name',
        'given_names',
        'last_name',
        'organization_name',
        'email',
    ]


class MembershipAdmin(admin.ModelAdmin):
    # search_fields has to be set so get_search_results is called
    search_fields = ['*ignored*']
    # Display as text id field, with search button
    raw_id_fields = ['person', 'billing_contact', 'tech_contact', 'organization']

    def get_search_results(self, request, queryset, search_term):
        """Use same search as on Sikteeri site for Django Admin"""
        qs = Membership.search(search_term)
        return qs, False


admin.site.register(Membership, MembershipAdmin)
admin.site.register(Contact, ContactAdmin)
admin.site.register(Fee)
admin.site.register(BillingCycle)
admin.site.register(Bill)
admin.site.register(Payment)


class InvoicingDetailsAdmin(admin.ModelAdmin):
    """For the rare cases the member pages do not cover, such as ending a
    pause of e-invoicing by hand."""
    raw_id_fields = ['membership']
    list_display = ['membership', 'channel', 'einvoice_address', 'einvoice_operator', 'einvoice_paused_on']
    list_filter = ['channel']
    search_fields = ['=membership__id', 'einvoice_address']


admin.site.register(InvoicingDetails, InvoicingDetailsAdmin)
