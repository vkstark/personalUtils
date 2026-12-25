#!/usr/bin/env python3
"""
DataConvert - Universal Data Format Converter
Convert between JSON, YAML, CSV, XML, TOML, and more with validation.

Author: Vishal Kumar
License: MIT
"""

import os
import sys
import argparse
import json
import re
import csv
import datetime
import xml.etree.ElementTree as ET
import xml.dom.minidom as minidom
from xml.parsers.expat import ExpatError
from pathlib import Path
from typing import Any, Dict, List, Optional
from io import StringIO

# Try to import optional dependencies
try:
    import yaml
    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False

try:
    import toml
    TOML_AVAILABLE = True
except ImportError:
    try:
        import tomli as toml
        import tomli_w
        TOML_AVAILABLE = True
    except ImportError:
        TOML_AVAILABLE = False

# Element or attribute name (https://www.w3.org/TR/xml/#NT-Name; \w would miss the
# combining marks many scripts need), optionally with ElementTree's '{namespace}' prefix
_XML_NAME_START = (
    ':A-Z_a-z\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u02FF\u0370-\u037D\u037F-\u1FFF\u200C\u200D'
    '\u2070-\u218F\u2C00-\u2FEF\u3001-\uD7FF\uF900-\uFDCF\uFDF0-\uFFFD\U00010000-\U000EFFFF'
)
_XML_NAME_RE = re.compile(
    rf'(\{{[^{{}}]*\}})?[{_XML_NAME_START}]'
    rf'[{_XML_NAME_START}.0-9\u00B7\u0300-\u036F\u203F\u2040\-]*'
)

# Color codes for terminal output
class Colors:
    RESET = '\033[0m'
    BOLD = '\033[1m'
    DIM = '\033[2m'

    # Text colors
    RED = '\033[31m'
    GREEN = '\033[32m'
    YELLOW = '\033[33m'
    BLUE = '\033[34m'
    MAGENTA = '\033[35m'
    CYAN = '\033[36m'

    # Bright colors
    BRIGHT_RED = '\033[91m'
    BRIGHT_GREEN = '\033[92m'
    BRIGHT_YELLOW = '\033[93m'
    BRIGHT_BLUE = '\033[94m'
    BRIGHT_CYAN = '\033[96m'

class DataConverter:
    """Universal data format converter"""

    def __init__(self, colors: bool = True, pretty: bool = True, validate: bool = True):
        self.colors = colors and self._supports_color()
        self.pretty = pretty
        self.validate = validate

    def _supports_color(self) -> bool:
        """Check if terminal supports color output"""
        return (hasattr(sys.stdout, 'isatty') and sys.stdout.isatty() and
                os.getenv('TERM') != 'dumb')

    def _colorize(self, text: str, color: str) -> str:
        """Apply color to text if colors are enabled"""
        if not self.colors:
            return text
        return f"{color}{text}{Colors.RESET}"

    def detect_format(self, filepath: str) -> Optional[str]:
        """Detect file format from extension"""
        ext = Path(filepath).suffix.lower()
        format_map = {
            '.json': 'json',
            '.yaml': 'yaml',
            '.yml': 'yaml',
            '.csv': 'csv',
            '.xml': 'xml',
            '.toml': 'toml'
        }
        return format_map.get(ext)

    def read_file(self, filepath: str, format: Optional[str] = None) -> Any:
        """Read and parse file"""
        if format is None:
            format = self.detect_format(filepath)
            if format is None:
                raise ValueError(f"Cannot detect format for {filepath}")

        print(self._colorize(f"Reading {format.upper()} file: {filepath}", Colors.CYAN))

        # utf-8-sig: a BOM would otherwise end up in the first key or break parsing
        with open(filepath, 'r', encoding='utf-8-sig') as f:
            content = f.read()

        if format == 'json':
            return self._parse_json(content)
        elif format == 'yaml':
            return self._parse_yaml(content)
        elif format == 'csv':
            return self._parse_csv(content)
        elif format == 'xml':
            return self._parse_xml(content)
        elif format == 'toml':
            return self._parse_toml(content)
        else:
            raise ValueError(f"Unsupported format: {format}")

    def write_file(self, data: Any, filepath: str, format: Optional[str] = None,
                   overwrite: bool = False):
        """Write data to file in specified format"""
        if format is None:
            format = self.detect_format(filepath)
            if format is None:
                raise ValueError(f"Cannot detect format for {filepath}")

        # Don't silently clobber an existing file; require explicit --overwrite.
        if not overwrite and os.path.exists(filepath):
            raise ValueError(
                f"Output file already exists: {filepath}. Pass --overwrite to replace it."
            )

        print(self._colorize(f"Writing {format.upper()} file: {filepath}", Colors.CYAN))

        if format == 'json':
            content = self._to_json(data)
        elif format == 'yaml':
            content = self._to_yaml(data)
        elif format == 'csv':
            content = self._to_csv(data)
        elif format == 'xml':
            content = self._to_xml(data)
        elif format == 'toml':
            content = self._to_toml(data)
        else:
            raise ValueError(f"Unsupported format: {format}")

        # Check before opening: 'w' truncates, which would destroy an existing file
        try:
            content.encode('utf-8')
        except UnicodeEncodeError as e:
            raise ValueError(f"Cannot write {filepath}, it is left unchanged: {e}")

        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(content)

        print(self._colorize(f"✓ Successfully wrote to {filepath}", Colors.GREEN))

    # JSON handlers
    def _parse_json(self, content: str) -> Any:
        """Parse JSON string"""
        try:
            return json.loads(content)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON: {e}")

    def _json_ready(self, data: Any) -> Any:
        """Replace dates and times, which YAML and TOML have but JSON lacks, by ISO strings"""
        if isinstance(data, dict):
            return {self._json_ready(key): self._json_ready(value)
                    for key, value in data.items()}
        if isinstance(data, list):
            return [self._json_ready(item) for item in data]
        if isinstance(data, (datetime.date, datetime.time)):
            return data.isoformat()
        return data

    def _to_json(self, data: Any) -> str:
        """Convert data to JSON string"""
        data = self._json_ready(data)
        if self.pretty:
            return json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True)
        else:
            return json.dumps(data, ensure_ascii=False)

    # YAML handlers
    def _parse_yaml(self, content: str) -> Any:
        """Parse YAML string"""
        if not YAML_AVAILABLE:
            raise ValueError("PyYAML is not installed. Install with: pip install pyyaml")
        try:
            return yaml.safe_load(content)
        except yaml.YAMLError as e:
            raise ValueError(f"Invalid YAML: {e}")

    def _to_yaml(self, data: Any) -> str:
        """Convert data to YAML string"""
        if not YAML_AVAILABLE:
            raise ValueError("PyYAML is not installed. Install with: pip install pyyaml")
        return yaml.dump(data, default_flow_style=False, allow_unicode=True, sort_keys=True)

    # CSV handlers
    def _parse_csv(self, content: str) -> List[Dict]:
        """Parse CSV string"""
        try:
            reader = csv.DictReader(StringIO(content))
            return list(reader)
        except Exception as e:
            raise ValueError(f"Invalid CSV: {e}")

    def _to_csv(self, data: Any) -> str:
        """Convert data to CSV string"""
        if not isinstance(data, list):
            raise ValueError("CSV conversion requires a list of dictionaries")

        if not data:
            return ""

        if not all(isinstance(row, dict) for row in data):
            raise ValueError("CSV conversion requires a list of dictionaries")

        # Rows may have different keys: use all of them, in order of appearance
        fieldnames = list(dict.fromkeys(key for row in data for key in row))
        output = StringIO()
        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(data)
        return output.getvalue()

    # XML handlers
    def _parse_xml(self, content: str) -> Dict:
        """Parse XML string"""
        try:
            root = ET.fromstring(content)
            return self._xml_to_dict(root)
        except ET.ParseError as e:
            raise ValueError(f"Invalid XML: {e}")

    def _xml_to_dict(self, element: ET.Element) -> Dict:
        """Convert XML element to dictionary"""
        result = {}

        # Add attributes
        if element.attrib:
            result['@attributes'] = element.attrib

        # Add text content
        if element.text and element.text.strip():
            result['@text'] = element.text.strip()

        # Add child elements
        children = {}
        for child in element:
            child_data = self._xml_to_dict(child)
            tag = child.tag

            if tag in children:
                # Multiple children with same tag - convert to list
                if not isinstance(children[tag], list):
                    children[tag] = [children[tag]]
                children[tag].append(child_data)
            else:
                children[tag] = child_data

        if children:
            result.update(children)

        # If result only has @text, return just the text
        if result.keys() == {'@text'}:
            return result['@text']

        return result if result else None

    def _to_xml(self, data: Any, root_name: str = 'root') -> str:
        """Convert data to XML string"""
        root = ET.Element(self._xml_name(root_name))
        self._dict_to_xml(data, root)

        content = ET.tostring(root, encoding='unicode')

        # ElementTree happily writes characters XML does not allow, so parse it back
        try:
            reparsed = minidom.parseString(content)
        except ExpatError as e:
            raise ValueError(f"Data cannot be represented as XML: {e}")

        return reparsed.toprettyxml(indent="  ") if self.pretty else content

    def _xml_name(self, key: Any) -> str:
        """Check that a key can be used as an XML element or attribute name"""
        name = str(key)
        if not _XML_NAME_RE.fullmatch(name):
            raise ValueError(f"Key {name!r} is not a valid XML name; rename it before converting")
        if not name.isascii():
            # Python's parser lacks some scripts (e.g. Khmer) that XML has since added
            try:
                ET.fromstring(f"<{name.split('}')[-1].replace(':', '_')}/>")
            except ET.ParseError:
                raise ValueError(f"Key {name!r} has characters that Python's XML parser "
                                 "cannot read back; rename it before converting")
        return name

    def _dict_to_xml(self, data: Any, parent: ET.Element):
        """Convert dictionary to XML elements"""
        if isinstance(data, dict):
            for key, value in data.items():
                if key == '@attributes':
                    for name, attribute in value.items():
                        parent.set(self._xml_name(name), attribute)
                elif key == '@text':
                    parent.text = str(value)
                elif isinstance(value, list):
                    for item in value:
                        child = ET.SubElement(parent, self._xml_name(key))
                        self._dict_to_xml(item, child)
                else:
                    child = ET.SubElement(parent, self._xml_name(key))
                    self._dict_to_xml(value, child)
        elif isinstance(data, list):
            for item in data:
                child = ET.SubElement(parent, 'item')
                self._dict_to_xml(item, child)
        else:
            parent.text = str(data)

    # TOML handlers
    def _parse_toml(self, content: str) -> Dict:
        """Parse TOML string"""
        if not TOML_AVAILABLE:
            raise ValueError("TOML library is not installed. Install with: pip install toml or tomli")
        try:
            if hasattr(toml, 'loads'):
                return toml.loads(content)
            else:
                # Using tomli
                return toml.loads(content)
        except Exception as e:
            raise ValueError(f"Invalid TOML: {e}")

    def _to_toml(self, data: Any) -> str:
        """Convert data to TOML string"""
        if not TOML_AVAILABLE:
            raise ValueError("TOML library is not installed. Install with: pip install toml or tomli-w")

        if not isinstance(data, dict):
            raise ValueError("TOML conversion requires a dictionary")

        try:
            if hasattr(toml, 'dumps'):
                return toml.dumps(data)
            else:
                # Using tomli_w
                output = StringIO()
                tomli_w.dump(data, output)
                return output.getvalue()
        except Exception as e:
            raise ValueError(f"Cannot convert to TOML: {e}")

    def convert(self, input_file: str, output_file: str,
                input_format: Optional[str] = None,
                output_format: Optional[str] = None,
                overwrite: bool = False):
        """Convert file from one format to another"""
        # Read input
        data = self.read_file(input_file, input_format)

        # Validate if enabled
        if self.validate:
            self._validate_data(data, output_format or self.detect_format(output_file))

        # Write output
        self.write_file(data, output_file, output_format, overwrite=overwrite)

    def _validate_data(self, data: Any, format: str):
        """Validate data for target format"""
        if format == 'csv':
            if not isinstance(data, list):
                raise ValueError("CSV format requires data to be a list of dictionaries")
            if data and not isinstance(data[0], dict):
                raise ValueError("CSV format requires list of dictionaries")

        elif format == 'toml':
            if not isinstance(data, dict):
                raise ValueError("TOML format requires data to be a dictionary")

def main():
    """Main function with command line interface"""
    parser = argparse.ArgumentParser(
        description="DataConvert - Universal Data Format Converter",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Supported Formats:
  - JSON (.json)
  - YAML (.yaml, .yml)  [requires: pip install pyyaml]
  - CSV  (.csv)
  - XML  (.xml)
  - TOML (.toml)        [requires: pip install toml or tomli tomli-w]

Examples:
  # Auto-detect formats from extensions
  %(prog)s data.json output.yaml

  # Explicit format specification
  %(prog)s -i json -o yaml data.txt output.txt

  # Convert with validation
  %(prog)s --validate config.yaml config.toml

  # Minified output
  %(prog)s --no-pretty data.yaml output.json

  # Convert CSV to JSON
  %(prog)s users.csv users.json

  # Multiple conversions
  for file in *.json; do
      %(prog)s "$file" "$${file%%.json}.yaml"
  done
        """)

    parser.add_argument('input', help='Input file path')
    parser.add_argument('output', help='Output file path')

    # Format options
    parser.add_argument('-i', '--input-format',
                       choices=['json', 'yaml', 'csv', 'xml', 'toml'],
                       help='Input format (auto-detected from extension if not specified)')
    parser.add_argument('-o', '--output-format',
                       choices=['json', 'yaml', 'csv', 'xml', 'toml'],
                       help='Output format (auto-detected from extension if not specified)')

    # Conversion options
    parser.add_argument('--no-pretty', action='store_true',
                       help='Disable pretty printing/formatting')
    parser.add_argument('--no-validate', action='store_true',
                       help='Skip data validation')
    parser.add_argument('--overwrite', action='store_true',
                       help='Replace the output file if it already exists')
    parser.add_argument('--no-color', action='store_true',
                       help='Disable colored output')

    # XML-specific options
    parser.add_argument('--xml-root', default='root',
                       help='Root element name for XML output (default: root)')

    # Version
    parser.add_argument('--version', action='version', version='%(prog)s 1.0.0')

    args = parser.parse_args()

    try:
        # Create converter
        converter = DataConverter(
            colors=not args.no_color,
            pretty=not args.no_pretty,
            validate=not args.no_validate
        )

        # Convert
        converter.convert(
            args.input,
            args.output,
            args.input_format,
            args.output_format,
            overwrite=args.overwrite
        )

        if not args.no_color:
            print(f"{Colors.BRIGHT_GREEN}✓ Conversion completed successfully!{Colors.RESET}")
        else:
            print("\n✓ Conversion completed successfully!")

    except FileNotFoundError as e:
        print(f"Error: File not found: {e}", file=sys.stderr)
        sys.exit(1)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == '__main__':
    main()
