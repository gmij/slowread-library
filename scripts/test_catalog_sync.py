import importlib.util, json, tempfile, unittest
from unittest.mock import patch
from urllib.error import HTTPError
from pathlib import Path
spec = importlib.util.spec_from_file_location('sync_catalog', Path(__file__).with_name('sync_catalog.py'))
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)

class CatalogSyncTests(unittest.TestCase):
    def test_editions_do_not_merge_on_title_and_curated_mappings_are_stable(self):
        raw = b'Text#,Type,Issued,Title,Language,Authors,Subjects,LoCC,Bookshelves\n1,Text,2000-01-01,Same title,en,Author,Novel,P,Category: Novels\n2,Text,2000-01-01,Same title,fr,Author,Novel,P,Category: Novels\n3,Sound,2000-01-01,Audio,en,Author,,,\n'
        records = sync.from_csv(raw)
        self.assertEqual(len(records), 2)
        with tempfile.TemporaryDirectory() as root:
            output = Path(root)
            totals = sync.build(records, output)
            rows = json.loads((output / 'editions/0.json').read_text('utf-8'))
            self.assertNotEqual(rows['1']['canonicalId'], rows['2']['canonicalId'])
            stable_id = rows['1']['canonicalId']
            records[1]['title'] = 'Corrected title'
            sync.build(records, output)
            rows = json.loads((output / 'editions/0.json').read_text('utf-8'))
            self.assertEqual(rows['1']['canonicalId'], stable_id)
            self.assertNotEqual(rows['1']['metadataHash'], rows['2']['metadataHash'])
            totals = sync.build(records, output, {'gutenberg-2': stable_id})
            self.assertEqual(totals['canonicalBooks'], 1)
            self.assertEqual(totals['totalBooks'], 2)
    def test_generation_is_byte_deterministic(self):
        with tempfile.TemporaryDirectory() as root:
            output = Path(root)
            records = sync.from_csv(b'Text#,Type,Issued,Title,Language,Authors,Subjects,LoCC,Bookshelves\n1,Text,2000-01-01,Example title,en,Author,Subject,P,Category: Novels\n')
            sync.build(records, output)
            original = {p.relative_to(output).as_posix(): p.read_bytes() for p in output.rglob('*.json')}
            sync.build(records, output)
            self.assertEqual(original, {p.relative_to(output).as_posix(): p.read_bytes() for p in output.rglob('*.json')})

    def test_failed_build_keeps_active_manifest(self):
        with tempfile.TemporaryDirectory() as root:
            metadata = Path(root) / 'metadata'
            metadata.mkdir()
            active = {'schemaVersion': 1, 'version': 'v-' + 'a' * 20, 'totalBooks': 1000}
            manifest = metadata / 'manifest.json'
            manifest.write_text(json.dumps(active), encoding='utf-8')
            csv_path = Path(root) / 'catalog.csv'
            csv_path.write_text('Text#,Type,Issued,Title,Language,Authors,Subjects,LoCC,Bookshelves\n' + ''.join(f'{i},Text,2000-01-01,Book {i},en,Author,,,\n' for i in range(1, 1001)))
            with patch('sys.argv', ['sync', '--root', root, '--csv', str(csv_path)]), patch.object(sync, 'build', side_effect=RuntimeError('interrupted')):
                with self.assertRaises(RuntimeError):
                    sync.main()
            self.assertEqual(json.loads(manifest.read_text()), active)

    def test_all_full_sources_unavailable_keeps_active_manifest(self):
        with tempfile.TemporaryDirectory() as root:
            metadata = Path(root) / 'metadata'
            edition = metadata / ('v-' + 'a' * 20) / 'editions'
            edition.mkdir(parents=True)
            (edition / '0.json').write_text(json.dumps({
                '1': {'title': 'Book 1', 'authors': ['Author'], 'languages': ['en']}
            }), encoding='utf-8')
            manifest = metadata / 'manifest.json'
            active = {
                'schemaVersion': 1, 'version': 'v-' + 'a' * 20,
                'totalBooks': 1000, 'canonicalBooks': 1000,
                'authors': 1, 'shelves': 1
            }
            manifest.write_text(json.dumps(active), encoding='utf-8')

            with patch('sys.argv', ['sync', '--root', root, '--mode', 'full']), \
                 patch.object(sync, 'get_from_sources', side_effect=TimeoutError('network unavailable')), \
                 patch.object(sync, 'from_gutendex', side_effect=TimeoutError('Gutendex timeout')), \
                 patch.object(sync, 'build', side_effect=AssertionError('should not build')):
                sync.main()

            self.assertEqual(json.loads(manifest.read_text()), active)

    def test_incremental_sync_falls_back_to_csv_when_rss_is_unavailable(self):
        with tempfile.TemporaryDirectory() as root:
            metadata = Path(root) / 'metadata'
            edition = metadata / ('v-' + 'a' * 20) / 'editions'
            edition.mkdir(parents=True)
            (edition / '0.json').write_text(json.dumps({
                '1': {'title': 'Book 1', 'authors': ['Author'], 'languages': ['en'],
                      'rights': 'Public domain', 'assets': {'rdf': 'old'}}
            }), encoding='utf-8')
            manifest = metadata / 'manifest.json'
            manifest.write_text(json.dumps({
                'schemaVersion': 1, 'version': 'v-' + 'a' * 20,
                'totalBooks': 1000, 'canonicalBooks': 1000, 'authors': 1, 'shelves': 1
            }), encoding='utf-8')
            csv_data = ('Text#,Type,Issued,Title,Language,Authors,Subjects,LoCC,Bookshelves\n' +
                        ''.join(f'{number},Text,2000-01-01,Book {number},en,Author,Novel,P,Category: Novels\n'
                                for number in range(1, 1001))).encode('utf-8')

            def unavailable(url):
                if url == sync.RSS_URL:
                    raise HTTPError(url, 503, 'Service Unavailable', {}, None)
                return csv_data

            with patch('sys.argv', ['sync', '--root', root, '--mode', 'incremental']), patch.object(sync, 'get', side_effect=unavailable), patch.object(sync, 'build', return_value={
                'totalBooks': 1000, 'canonicalBooks': 1000, 'authors': 1, 'shelves': 1
            }) as build:
                sync.main()
            records = build.call_args.args[0]
            self.assertEqual(records[1]['rights'], 'Public domain')
            self.assertEqual(records[1]['assets'], {'rdf': 'old'})

    def test_rejects_changed_schema(self):
        with self.assertRaises(ValueError):
            sync.from_csv(b'id,name\n1,test\n')

    def test_primary_rss_failure_uses_odU_mirror(self):
        with patch.object(sync, 'get', side_effect=lambda url: (
            b'<rss><item><link>https://www.gutenberg.org/ebooks/1342</link></item></rss>'
            if url == sync.ODU_MIRROR_BASE + '/cache/epub/feeds/today.rss'
            else (_ for _ in ()).throw(HTTPError(url, 503, 'Service Unavailable', {}, None))
        )):
            data, source = sync.get_from_sources(sync.RSS_URLS)
            self.assertEqual(source, sync.ODU_MIRROR_BASE + '/cache/epub/feeds/today.rss')
            self.assertIn(b'1342', data)

    def test_gutendex_json_is_converted_to_catalog_record(self):
        results = [{
            'id': number,
            'title': f'Book {number}',
            'authors': [{'name': 'Author'}],
            'languages': ['en'],
            'subjects': ['Fiction'],
            'bookshelves': ['Category: Fiction'],
            'copyright': False,
            'formats': {'application/epub+zip': f'https://example.org/{number}.epub'}
        } for number in list(range(1, 1001)) + [1342]]
        payload = json.dumps({'results': results, 'next': None}).encode('utf-8')
        with patch.object(sync, 'get', return_value=payload):
            records = sync.from_gutendex()
        self.assertEqual(len(records), 1001)
        self.assertEqual(records[1342]['languages'], ['en'])
        self.assertEqual(records[1342]['assets']['epub'], 'https://example.org/1342.epub')

    def test_rdf_preserves_languages_rights_and_creator(self):
        xml = '''<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:pgterms="http://www.gutenberg.org/2009/pgterms/" xmlns:dcterms="http://purl.org/dc/terms/"><pgterms:ebook rdf:about="ebooks/1342"><dcterms:title>Pride and Prejudice</dcterms:title><dcterms:creator><pgterms:agent><pgterms:name>Austen, Jane</pgterms:name></pgterms:agent></dcterms:creator><dcterms:language><rdf:Description><rdf:value>en</rdf:value></rdf:Description></dcterms:language><dcterms:rights>Public domain in the USA.</dcterms:rights></pgterms:ebook></rdf:RDF>'''
        number, record = sync.from_rdf(xml.encode())
        self.assertEqual(number, 1342)
        self.assertEqual(record['languages'], ['en'])
        self.assertEqual(record['authors'], ['Austen, Jane'])
        self.assertIn('Public domain', record['rights'])

if __name__ == '__main__':
    unittest.main()
