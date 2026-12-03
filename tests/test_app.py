import copy,json,tempfile,unittest,threading,urllib.request,urllib.error
from pathlib import Path
from app import Store, Conflict, handler, ThreadingHTTPServer, validate

class StockTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=Store(Path(self.tmp.name)/'test.sqlite3')
        self.payload={'batch_id':'a','items':[{'sku':'1','name':'Сканер','warehouse':'A','quantity':2,'minimum':5,'unit_cost':100.25}]}
    def test_report(self):
        self.store.ingest(self.payload);r=self.store.report()
        self.assertEqual((r['stock_value'],r['purchase_cost'],r['shortages']),(200.5,300.75,1))
    def test_duplicate(self):
        self.store.ingest(self.payload);self.assertTrue(self.store.ingest(self.payload)['duplicate']);self.assertEqual(len(self.store.history()),1)
    def test_conflict(self):
        self.store.ingest(self.payload);self.payload['items'][0]['quantity']=3
        with self.assertRaises(Conflict):self.store.ingest(self.payload)
        self.assertEqual(self.store.report()['stock_value'],200.5)
    def test_invalid(self):
        for value in [-1,True,'NaN','1.0001',None]:
            p=copy.deepcopy(self.payload);p['items'][0]['quantity']=value
            with self.subTest(value=value),self.assertRaises(ValueError):validate(p)
        self.assertEqual(self.store.history(),[])
    def test_duplicate_rows(self):
        self.payload['items']*=2
        with self.assertRaises(ValueError):self.store.ingest(self.payload)
    def test_new_snapshot(self):
        self.store.ingest(self.payload);p=copy.deepcopy(self.payload);p['batch_id']='b';p['items'][0]['quantity']=10;self.store.ingest(p)
        self.assertEqual(self.store.report()['shortages'],0);self.assertEqual(len(self.store.history()),2)
    def test_empty(self):self.assertEqual(self.store.report()['positions'],0)
    def test_http(self):
        server=ThreadingHTTPServer(('127.0.0.1',0),handler(self.store,'test-secret'));thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(thread.join,2);self.addCleanup(server.shutdown)
        url=f'http://127.0.0.1:{server.server_port}'
        def post(token):return urllib.request.urlopen(urllib.request.Request(url+'/api/v1/snapshots',data=json.dumps(self.payload).encode(),headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'}))
        with self.assertRaises(urllib.error.HTTPError) as ctx:post('wrong')
        self.assertEqual(ctx.exception.code,401)
        with post('test-secret') as r:self.assertEqual(r.status,201)
        with post('test-secret') as r:self.assertEqual(r.status,200)
        with urllib.request.urlopen(url+'/api/v1/report') as r:self.assertEqual(json.load(r)['shortages'],1)
        with urllib.request.urlopen(url+'/') as r:self.assertIn(b'STOCK / ANALYTICS',r.read())
        with urllib.request.urlopen(url+'/api/v1/report.csv') as r:self.assertIn(b'purchase_cost',r.read())
if __name__=='__main__':unittest.main()
