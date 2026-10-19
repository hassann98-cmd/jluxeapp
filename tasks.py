from celery_app import celery

@celery.task(bind=True)
def sync_mapped_stocks_task(self, products_list):
    """
    Task async برای sync کردن محصولات به WooCommerce
    """
    from app import sync_mapped_stocks
    
    try:
        report = sync_mapped_stocks(products_list)
        return {
            'status': 'completed',
            'report': report
        }
    except Exception as e:
        return {
            'status': 'failed',
            'error': str(e)
        }
